"""A throwaway project for tests: a real Git repository with lanecrew set up in it, and a clock that can be moved."""

from __future__ import annotations

import atexit
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from functools import lru_cache
from pathlib import Path
from unittest import mock

from lanecrew import cli, demo, inbox, jobs, lanes, pulls
from lanecrew.app import App
from lanecrew.forge import Verdict
from lanecrew.mergequeue import MergeQueue

# The project under test: numbers in facts/*.txt, and a gate that fails when they add up to more than 10. So two changes
# can each be fine and break the project together, without a conflict that Git could see.
CHECK = """\
import pathlib, sys
total = sum(int(path.read_text()) for path in pathlib.Path("facts").glob("*.txt"))
print("total is", total)
sys.exit(0 if total <= 10 else 1)
"""
BODY = "Evidence: the gate passed.\nNoticed: nothing."


def git(*args: str, cwd: Path) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8")
    if done.returncode:
        raise AssertionError(f"git {' '.join(args)}: {done.stderr}")
    return done.stdout


@lru_cache
def template() -> Path:
    """The project and its bare remote, made once and copied for each test. run.py shares one among all its processes."""
    if os.environ.get("LANECREW_TEST_TEMPLATE"):
        return Path(os.environ["LANECREW_TEST_TEMPLATE"])
    folder = Path(tempfile.mkdtemp(prefix="lanecrew-template-")).resolve()
    atexit.register(demo.remove_folder, folder)
    root = folder / "project"
    (root / "facts").mkdir(parents=True)
    (root / "check.py").write_text(CHECK, encoding="utf-8", newline="\n")
    (root / "facts" / "base.txt").write_text("1\n", encoding="utf-8", newline="\n")
    (root / "shared.txt").write_text("shared\n", encoding="utf-8", newline="\n")
    git("init", "--quiet", "--template=", "--initial-branch", "main", cwd=root)
    with open(root / ".git" / "config", "a", encoding="utf-8") as file:
        file.write("[user]\n\tname = Test\n\temail = test@example.invalid\n[commit]\n\tgpgsign = false\n[core]\n\tautocrlf = false\n")
    git("add", ".", cwd=root)
    git("commit", "--quiet", "-m", "base", cwd=root)
    git("clone", "--quiet", "--bare", "--template=", str(root), str(folder / "remote.git"), cwd=folder)
    return folder


class Clock:
    """Real time plus an offset, so that files touched now and times in the state file fit together.

    Once stopped, it moves only when it is told to, so a test counts the same minutes on a slow computer.
    """

    def __init__(self) -> None:
        self.ahead = 0.0
        self.stopped = 0.0

    def __call__(self) -> float:
        return (self.stopped or time.time()) + self.ahead

    def stop(self) -> None:
        self.stopped = time.time()

    def forward(self, minutes: float) -> None:
        self.ahead += minutes * 60


class ProjectTest(unittest.TestCase):
    """A test with a repository of its own in `self.root`. Subclasses choose the mode and whether there is a remote."""

    mode = "local"
    remote = False
    settings = ""

    def setUp(self) -> None:
        folder = Path(tempfile.mkdtemp(prefix="lanecrew-test-")).resolve()
        self.addCleanup(demo.remove_folder, folder)
        self.root = folder / "project"
        shutil.copytree(template() / "project", self.root)
        if self.remote:
            self.bare = folder / "remote.git"
            shutil.copytree(template() / "remote.git", self.bare)
            with open(self.root / ".git" / "config", "a", encoding="utf-8") as file:
                url = self.bare.as_posix()
                file.write(f'[remote "origin"]\n\turl = {url}\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n')
            git("fetch", "--quiet", "origin", cwd=self.root)
        gate = json.dumps([sys.executable, "check.py"])
        text = f'[gate]\ncommand = {gate}\n[queue]\nmode = "{self.mode}"\n{self.settings}'
        (self.root / "lanecrew.toml").write_text(text, encoding="utf-8")
        (self.root / ".git" / "info").mkdir(exist_ok=True)
        (self.root / ".git" / "info" / "exclude").write_text("lanecrew.toml\n", encoding="utf-8")
        self.clock = Clock()
        self.verdicts: dict[str, Verdict] = {}

    def app(self, session: str = "") -> App:
        app = App(self.root, session, self.clock)
        self.addCleanup(app.store.close)
        return app

    # ---- the plan

    def plan(self, *rows: str | dict, cap: int = 3, start: bool = True) -> App:
        """Write a plan with these lanes and a brief for each, and start it as session "boss"."""
        lines = [f'name = "test"\ncap = {cap}']
        app = self.app("boss")
        app.cfg.path("briefs").mkdir(exist_ok=True)
        for row in rows:
            row = {"id": row} if isinstance(row, str) else row
            lines.append("[[lane]]\n" + "\n".join(f"{key} = {json.dumps(value)}" for key, value in row.items()))
            self.brief(row["id"])
        app.cfg.path("plan.toml").write_text("\n".join(lines), encoding="utf-8")
        if start:
            app.store.set("batch", {"name": "test", "state": "running", "started": self.clock(), "base": ""})
            app.store.set("orchestrator", "boss")
            app.advance()
        return app

    def brief(self, lane: str, text: str = "# Work\n\n## Acceptance criteria\n\n- It works.\n") -> None:
        (self.root / ".lanecrew" / "briefs" / f"{lane}.md").write_text(text, encoding="utf-8")

    # ---- a worker's steps, without the waiting

    def take(self, lane: str, session: str = "") -> tuple[App, lanes.Held]:
        """Let a session wait for a lane, and claim it."""
        app = self.app(session or f"s-{lane}")
        lanes.register(app.store, app.session, lane)
        app.advance()
        held = lanes.claim(app.store, app.session)
        app.repo.add_worktree(lane)
        return app, held

    def write(self, app: App, lane: str, files: dict[str, str], message: str = "work") -> str:
        """Commit files in a lane's worktree."""
        folder = app.repo.worktree(lane)
        for name, text in files.items():
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(text, encoding="utf-8", newline="\n")
        git("add", ".", cwd=folder)
        git("commit", "--quiet", "-m", message, cwd=folder)
        return git("rev-parse", "HEAD", cwd=folder).strip()

    def mark_tested(self, app: App, lane: str, ok: bool = True) -> None:
        """A gate receipt for the lane's last commit, without running the gate."""
        head = app.repo.rev("HEAD", cwd=app.repo.worktree(lane))
        jobs.keep_receipt(app.store, "gate", head, "not-a-tree", ok, {"log": "gate.log", "lane": lane})

    def deliver(self, lane: str, files: dict[str, str], session: str = "") -> App:
        """Take a lane, do its work and queue it."""
        app, held = self.take(lane, session)
        self.write(app, lane, files)
        self.mark_tested(app, lane)
        pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, held, f"Work of {lane}", BODY)
        pulls.queue(app.cfg, app.store, app.repo, app.forge, held)
        app.advance()
        return app

    # ---- the queue, with checks that answer at once

    def queue(self, app: App) -> MergeQueue:
        def checks(commit: str) -> Verdict:
            if commit in self.verdicts:
                return self.verdicts[commit]
            numbers = git("grep", "-h", "", commit, "--", "facts", cwd=self.root).split()
            return Verdict("green" if sum(map(int, numbers)) <= 10 else "red", "the check")

        app.forge.checks = checks
        return MergeQueue(app.cfg, app.store, app.repo, app.forge)

    def run_queue(self, queue: MergeQueue) -> None:
        """Let the queue go on until it waits for something."""
        while queue.step():
            pass

    def events(self) -> list[str]:
        return [event["text"] for event in inbox.pending(self.app().store)]

    def state(self, lane: str) -> str:
        return self.row(lane)["state"]

    def row(self, lane: str):
        return self.app().store.one("SELECT * FROM lanes WHERE id = ?", lane)

    def on_main(self) -> set[str]:
        """The files on the main branch, where everyone else sees it."""
        where = self.bare if self.remote else self.root
        return set(git("ls-tree", "-r", "--name-only", "main", cwd=where).split())


class CommandTest(ProjectTest):
    """A test of the `lane` command from the outside."""

    def lane(self, *words, session="boss", code=0, stdin=""):
        """Run `lane ...` as a session and return what it printed."""
        out = io.StringIO()
        env = {"LANECREW_SESSION": session, "CLAUDE_CODE_SESSION_ID": "", "LANECREW_ROOT": str(self.root)}
        with mock.patch.dict(os.environ, env), mock.patch.object(sys, "stdin", io.StringIO(stdin)):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                got = cli.main(list(words))
        self.assertEqual(got, code, out.getvalue())
        return out.getvalue()
