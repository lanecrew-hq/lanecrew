"""Is a project ready for several lanes? `lane assess` tries it, in new copies like the ones that lanes get.

It measures, and says for each problem what to do. It gives no marks: nobody could say what 74 out of 100 means.
"""

from __future__ import annotations

import os
import re
import sys
import threading
import tomllib
import uuid
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import config, jobs, ports, project, scheduler
from .app import App
from .config import Config
from .demo import remove_folder
from .errors import FAILED, LaneError
from .integrity import TEST_PATH, matches
from .jobs import Result
from .words import count

NEW, SETUP, GATE = "new copy", "setup command", "gate command"
COPY = ".assess-"  # how the names of the copies begin. No lane can have such a name
SHOWN = 6  # so many files are named; the others are only counted
MAKE_IT = "https://github.com/lanecrew-hq/lanecrew/blob/main/docs/troubleshooting.md#the-gate-behaves-differently-in-a-worktree"

# What a file says after it was broken, by its ending. Where nothing is compiled, it can still be read and fails when it runs. So a
# linter in the gate has nothing to say, and only the tests can notice.
NOTE = "lane assess has broken this file on purpose"
BROKEN = {
    **dict.fromkeys((".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"), f'throw new Error("{NOTE}");\n'),
    ".py": f'raise RuntimeError("{NOTE}")\n',
    ".rb": f'raise "{NOTE}"\n',
    ".php": f'<?php throw new Exception("{NOTE}");\n',
    **dict.fromkeys((".c", ".cc", ".cpp", ".cs", ".dart", ".ex", ".fs", ".go", ".h", ".hpp", ".hs", ".java"), f"{NOTE}\n"),
    **dict.fromkeys((".jl", ".kt", ".lua", ".m", ".ml", ".pl", ".pm", ".rs", ".scala", ".swift", ".vb", ".zig"), f"{NOTE}\n"),
}
# These are read before any test runs. A gate that fails because of them has shown nothing.
SETTINGS = ("*.config.*", "*.d.ts", "conftest.py", "setup.py", "manage.py", "noxfile.py", "gulpfile.*", "Gruntfile.*", "build.rs")

NO_TESTS = """\
It decides what may land, so every mistake could. The usual reasons:
- It runs no tests, or its exit code gets lost, for example behind a | in the command.
- It tests your own folder and not the copy. A Python environment that all copies share does that after `pip install -e`. Let the
  setup command make one in each copy.
- It tests a build that only the setup command makes. Then the gate command has to build too."""
IN_THE_WAY = f"""\
Each of them passes alone, so they get in each other's way. Mostly they share a port, a database, or a file outside of their
folders. How to give every lane its own: {project.WEB_APPS}
Or two are too much for this computer, and a test runs into its time limit.
Until then, leave [gate] parallel at 1, and let all tests run through `lane gate` or `lane run`: those take turns."""


@dataclass
class Copy:
    """A new worktree of the main branch, and what has happened in it."""

    folder: Path
    env: dict[str, str]
    results: dict[str, Result] = field(default_factory=dict)  # of the commands that ran
    strays: dict[str, list[str]] = field(default_factory=dict)  # what Git shows after each step and did not show before it

    @property
    def name(self) -> str:
        return self.folder.name.lstrip(".")


def run(start: Path | None = None, setup: str | None = None, gate: str | None = None, say=print) -> int:
    """Try the main branch as it is now, and say what stands in the way of several lanes. Returns the exit code."""
    levels: list[str] = []

    def tell(level: str, text: str) -> None:
        levels.append(level)
        say(project.marked(level, text))

    root = config.find_root(start)
    new = not (root / config.FILE).exists()
    cfg = Config(root, config.merge(tomllib.loads(project.proposal(root)))) if new else config.load(root)
    cfg.project.setup = cfg.project.setup if setup is None else setup
    cfg.gate.command = gate or cfg.gate.command
    with closing(App(session="", cfg=cfg)) as app, jobs.ticket(cfg, app.store, "", "", "lane assess", "assess", say=say):
        commit = _begin(app, new and setup is None and gate is None, say, tell)
        copies = _plan(app)
        say("\nOne copy:")
        with _made(app, commit, copies[:1], tell):
            alone = _one(app, copies[0], tell)
        say("\nTwo copies at the same time:")
        if alone:
            with _made(app, commit, copies[1:], tell):
                _two(app, copies[1:], alone, tell)
        else:
            tell("note", "Not tried, because one alone does not pass.")
        if cfg.queue.mode != "local":
            say("\nOn GitHub:")
            for level, text in project.check_github(app):
                tell(level, text)
    if broken := levels.count("fix"):
        say(f"\n{count(broken, 'thing')} to fix before several lanes can work here.")
        return FAILED
    say("\nReady for several lanes. " + ("Next: `lane init`." if new else "`lane doctor` checks the rest."))
    if setup is not None or gate:
        say(f"Put the commands that you have tried here into {config.FILE}.")
    return 0


def _begin(app: App, guessed: bool, say, tell) -> str:
    """Say what is tried. Returns the commit."""
    cfg, repo = app.cfg, app.repo
    if scheduler.started(app.store):
        raise LaneError("A batch is running, and its work would disturb this. Run it before a batch, or after it.")
    if not cfg.gate.command:
        raise LaneError('Nothing here says how this project is tested. Say it yourself: lane assess --gate "<command>"')
    try:
        repo.fetch()
    except LaneError as error:
        tell("fix", f"{error}\nNo lane could start like that. The rest is about {repo.main_name} as it was the last time.")
    commit = repo.rev(repo.main_ref)
    if not commit:
        raise LaneError(f"There is no branch {repo.main_name}: see [project] main and remote in {config.FILE}.")
    gate = cfg.gate.command if isinstance(cfg.gate.command, str) else " ".join(cfg.gate.command)
    say(f"This tries {repo.main_name} at {commit[:10]} in new copies, as lanes get them. Your own folder stays as it is.")
    say(f"The setup command: {cfg.project.setup or '(none)'}\nThe gate command:  {gate}")
    if guessed:
        say('Both are guesses, because there is no lanecrew.toml yet. To try others: lane assess --setup "..." --gate "..."')
    say("The gate command runs up to four times.")
    if warning := project.not_pushed(repo):
        tell("note", warning)
    return commit


# ---- the copies --------------------------------------------------------------------------------------------------------


def _plan(app: App) -> list[Copy]:
    """Three copies that do not exist yet. None is used twice: a tool that remembers results by folder would run nothing."""
    for folder in _left_over(app):
        _removed(app, folder)
    numbers, mark = ports.spare(app.cfg, app.store, 3), uuid.uuid4().hex[:6]
    folders = [app.cfg.worktrees / f"{COPY}{mark}-{number}" for number in (1, 2, 3)]
    return [Copy(folder, {"LANECREW_LANE": folder.name[1:], **_path(), **own}) for folder, own in zip(folders, numbers, strict=True)]


def _left_over(app: App) -> list[Path]:
    """Copies of one that was killed. Only worktrees of this repository: the folder may have things of yours in it."""
    lines = app.repo.git("worktree", "list", "--porcelain").splitlines()
    known = [Path(line.removeprefix("worktree ")) for line in lines if line.startswith("worktree ")]
    return [folder for folder in known if folder.name.startswith(COPY) and folder.parent.resolve() == app.cfg.worktrees.resolve()]


def _path() -> dict[str, str]:
    """Without the folder that `uvx` puts in front: its Python would run the tests, and has none of the project's packages."""
    if sys.prefix == sys.base_prefix or os.environ.get("VIRTUAL_ENV"):
        return {}
    own = Path(sys.executable).parent
    return {"PATH": os.pathsep.join(part for part in os.environ.get("PATH", "").split(os.pathsep) if Path(part) != own)}


@contextmanager
def _made(app: App, commit: str, copies: list[Copy], tell):
    """The copies exist while the block runs."""
    try:
        app.cfg.worktrees.mkdir(parents=True, exist_ok=True)
        for copy in copies:
            app.repo.git("worktree", "add", "--quiet", "--detach", str(copy.folder), commit)
        yield
    finally:
        for copy in copies:
            if not _removed(app, copy.folder):
                text = f"{copy.folder.as_posix()} cannot be deleted. Has the gate command left a program running in it?"
                tell("note", f"{text} The folders of lanes would stay behind in the same way.")


def _removed(app: App, folder: Path) -> bool:
    """Delete a copy, whatever is in it. False when something holds on to it."""
    if folder.exists():
        remove_folder(Path(f"\\\\?\\{folder}") if os.name == "nt" else folder)  # with these signs, Windows accepts long paths
    app.repo.attempt("worktree", "unlock", str(folder))  # Git locks a worktree while it makes it, and may have been killed then
    app.repo.attempt("worktree", "prune")
    return not folder.exists()


def _try(app: App, copies: list[Copy]) -> None:
    """Prepare and test each copy, all of them at the same time."""
    stop = threading.Event()
    with ThreadPoolExecutor(len(copies)) as pool:
        tries = [pool.submit(_try_one, app, copy, lambda: not stop.is_set()) for copy in copies]
        try:
            while wait(tries, timeout=1).not_done:  # Windows notices Ctrl+C only between two waits
                pass
        except BaseException:
            stop.set()
            raise
    for each in tries:
        each.result()  # raises what has gone wrong in there


def _try_one(app: App, copy: Copy, wanted) -> None:
    """The setup command, then the gate command, until one of them fails."""
    cfg, before = app.cfg, set()
    for what, command in ((NEW, ""), (SETUP, cfg.project.setup), (GATE, cfg.gate.command)):
        if command:
            name = f"{copy.name}-{what.split()[0]}"
            copy.results[what] = jobs.run(cfg, command, copy.folder, name, cfg.gate.timeout_minutes, copy.env, wanted)
            if copy.results[what].code:
                return
        shown = set(app.repo.dirty(copy.folder))
        copy.strays[what], before = sorted(shown - before), shown


# ---- one copy ----------------------------------------------------------------------------------------------------------


def _one(app: App, copy: Copy, tell) -> Result | None:
    """Can a lane work in a copy at all? Returns how the gate command did, or None when it did not pass."""
    _try(app, [copy])
    missing = _missing(app, copy.folder)
    for what in (NEW, SETUP, GATE):
        result = copy.results.get(what)
        if result and result.code:
            tell("fix", f"{jobs.report(result, f'The {what}')}\n--- what to do ---\n{_reason(app, copy, missing)}")
            return None
        if result:
            tell("ok", jobs.report(result, f"The {what}"))
        _tell_strays(what, copy.strays[what], tell)
    if missing:
        text = f"Git ignores these, so a copy does not have them: {_some(missing)}. The gate command passes without them."
        tell("note", f"{text} If a session needs one, for example to run the app, let the setup command make it: {MAKE_IT}")
    _tell_blindness(app, copy, tell)
    return copy.results[GATE]


def _missing(app: App, folder: Path) -> list[str]:
    """What Git ignores in your own folder, and neither the setup nor the gate command has made in the copy. Only the names."""
    own = (app.cfg.state, app.cfg.worktrees, app.cfg.root / config.FILE)
    found = app.repo.git("ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z").split("\0")
    names = [name for name in found if name and not any((app.cfg.root / name).is_relative_to(place) for place in own)]
    return sorted((name for name in names if not (folder / name).exists()), key=lambda name: (name.count("/"), name))


def _some(names: list[str]) -> str:
    more = f" and {len(names) - SHOWN} more" if len(names) > SHOWN else ""
    return ", ".join(names[:SHOWN]) + more


def _reason(app: App, copy: Copy, missing: list[str]) -> str:
    """Why something fails in a copy, as far as one can tell from outside."""
    lines = ["Run it in your own folder too. If it fails there as well, repair that first: nothing could land."]
    if missing:
        lines.append(f"If not, the copy lacks something. It has only what Git has, and Git ignores these: {_some(missing)}.")
        lines.append(f"Let the setup command make what is needed: {MAKE_IT}")
    if (copy.folder / ".gitmodules").exists() and "submodule" not in app.cfg.project.setup:
        lines.append("Submodules are empty in a copy. The setup command can fill them: git submodule update --init --recursive")
    return "\n".join(lines)


def _tell_strays(what: str, lines: list[str], tell) -> None:
    """A lane has to commit or delete whatever Git shows before `lane gate` tests anything, so it must not come back each time."""
    changed = [line[3:] for line in lines if not line.startswith("??")]
    left = [line[3:] for line in lines if line.startswith("??")]
    if changed and what == NEW:
        text = f"Git shows changes in a copy that nobody has touched: {_some(changed)}. Mostly that is about the ends of lines."
        tell("fix", f"{text} Try `git add --renormalize .`, and commit what it changes.")
    elif changed:
        text = f"The {what} changes files that Git tracks: {_some(changed)}. Then it is not the commit that is tested, and it does not"
        tell("fix", f"{text} count. Leave out what writes them. For example, `npm ci` keeps the lock file as it is, `npm install` may not.")
    if left:
        text = f"The {what} leaves files that Git does not ignore: {_some(left)}. Each lane would have to delete them before its next"
        tell("fix", f"{text} gate. Add them to .gitignore.")


def _tell_blindness(app: App, copy: Copy, tell) -> None:
    """Break the code in the copy. A gate command that still passes would let every mistake land."""
    cfg, alone = app.cfg, copy.results[GATE]
    broken = _break(app, copy.folder)
    if not broken:
        tell("note", "No code was found in a language that this command knows. So it cannot say whether the gate command notices mistakes.")
        return
    minutes = max(2, 2 * alone.seconds / 60)  # tests may wait for an app that does not start any more
    result = jobs.run(cfg, cfg.gate.command, copy.folder, f"{copy.name}-broken", minutes, copy.env)
    files = f"{count(len(broken), 'file')} of the copy ({_some(broken)})"
    if result.code:
        text = f"The gate command notices mistakes: after {files} had been broken on purpose, it failed in {result.seconds:.0f} s."
        tell("ok", f"{text} Log: {result.log.as_posix()}")
    else:
        text = f"The gate command does not notice mistakes: {files} had been broken on purpose, and it passed."
        tell("fix", f"{text}\n{NO_TESTS}\nLog: {result.log.as_posix()}")


def _break(app: App, folder: Path) -> list[str]:
    """Write nonsense into all the code in a copy that is no test and no setting. Returns the names of the files."""
    commands = " ".join(text if isinstance(text, str) else " ".join(text) for text in (app.cfg.project.setup, app.cfg.gate.command))
    called, here, broken = set(re.split(r"[^\w.-]+", commands)), folder.resolve(), []
    for name in filter(None, app.repo.git("ls-files", "-z", cwd=folder).split("\0")):
        file, hidden = folder / name, any(part.startswith(".") for part in name.split("/"))
        if file.suffix not in BROKEN or hidden or TEST_PATH.search(name) or matches(name, SETTINGS) or file.name in called:
            continue
        if file.is_file() and file.resolve().is_relative_to(here):  # a link may lead out of the copy
            file.write_text(BROKEN[file.suffix], encoding="utf-8")
            broken.append(name)
    return broken


# ---- two copies --------------------------------------------------------------------------------------------------------


def _two(app: App, copies: list[Copy], alone: Result, tell) -> None:
    """Can two lanes work side by side, and is it worth it to test both at once?"""
    _try(app, copies)
    failed = [
        jobs.report(result, f"Copy {number}, the {what}")
        for number, copy in enumerate(copies, 1)
        for what, result in copy.results.items()
        if result.code
    ]
    if failed:
        tell("fix", "\n".join([*failed, "--- what to do ---", IN_THE_WAY]))
        return
    slowest = max(copy.results[GATE].seconds for copy in copies)
    if alone.seconds > 10 and slowest < alone.seconds / 4:
        text = (
            f"Both pass, but in {slowest:.0f} s, and the first copy took {alone.seconds:.0f} s. It seems that a cache has answered in the"
        )
        tell("note", f"{text} place of the tests. So this does not show whether two can run at the same time.")
        return
    text = f"Both pass. The gate command took {slowest:.0f} s, and one after the other would take {2 * alone.seconds:.0f} s."
    if app.cfg.gate.parallel == 1 and alone.seconds > 10 and slowest < 1.5 * alone.seconds:
        text += f" So `parallel = 2` under [gate] in {config.FILE} saves time."
    tell("ok", text)
