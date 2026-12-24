"""Find the project and read lanecrew.toml.

The file is always read from the main checkout, never from a lane's worktree, so a lane cannot loosen its own gate by
editing the copy on its branch. The same goes for the rules beside it, which say in words what is special about the project.
"""

from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path
from types import SimpleNamespace

from .errors import LaneError
from .words import read

FILE = "lanecrew.toml"
RULES = "lanecrew-rules.md"

# Every setting with its default. docs/configuration.md explains them; a test keeps the two in step.
SETTINGS: dict[str, dict[str, object]] = {
    "project": {
        "main": "main",
        "remote": "origin",
        "branch_prefix": "lane/",
        "state": ".lanecrew",
        "worktrees": "",
        "setup": "",
    },
    "gate": {
        "command": "",
        "timeout_minutes": 60,
        "parallel": 1,
        "protected": [".github/workflows/**", FILE, RULES],
    },
    "pull_request": {
        "required_lines": ["Evidence:", "Noticed:"],
        "review_above_lines": 400,
        "review_ignore": ["*.md", "*.lock", "*-lock.json", "*-lock.yaml"],
        "review_always": [],
    },
    "queue": {
        "mode": "github",
        "checks": [],
        "max_batch": 3,
        "label": "queue",
        "slow_after_minutes": 60,
    },
    "conductor": {
        "interval_seconds": 30,
        "stale_minutes": 45,
        "unclaimed_minutes": 10,
        "fixup_slots": 1,
        "group_seconds": 45,
    },
    "ports": {
        "names": [],
        "first": 20000,
    },
    "launch": {"command": []},
    "notify": {"command": []},
}

PORTS_EACH = 10  # in a row for every lane. The names take the first ones; an app that wants one more finds the next one free
MODES = ("github", "local", "manual")
AT_LEAST_ONE = {
    "gate.timeout_minutes",
    "gate.parallel",
    "queue.max_batch",
    "queue.slow_after_minutes",
    "conductor.interval_seconds",
    "conductor.stale_minutes",
    "conductor.unclaimed_minutes",
}


class Config:
    """The settings as attributes (`cfg.gate.command`), plus the paths that follow from them."""

    def __init__(self, root: Path, values: dict[str, dict[str, object]]):
        self.root = root
        self.values = values
        self.project = SimpleNamespace(**values["project"])
        self.gate = SimpleNamespace(**values["gate"])
        self.pull_request = SimpleNamespace(**values["pull_request"])
        self.queue = SimpleNamespace(**values["queue"])
        self.conductor = SimpleNamespace(**values["conductor"])
        self.ports = SimpleNamespace(**values["ports"])
        self.launch = SimpleNamespace(**values["launch"])
        self.notify = SimpleNamespace(**values["notify"])
        self.state = root / self.project.state
        self.worktrees = Path(os.path.normpath(root / self.project.worktrees)) if self.project.worktrees else self.state / "worktrees"

    def path(self, *parts: str) -> Path:
        """A path inside the state folder."""
        return self.state.joinpath(*parts)

    def branch(self, lane: str) -> str:
        return self.project.branch_prefix + lane


def find_root(start: Path | None = None) -> Path:
    """The main checkout of the repository around `start`, also from inside one of its linked worktrees."""
    if os.environ.get("LANECREW_ROOT"):
        return Path(os.environ["LANECREW_ROOT"]).resolve()
    start = (start or Path.cwd()).resolve()
    for folder in (start, *start.parents):
        dotgit = folder / ".git"
        if dotgit.is_dir():
            return folder
        if dotgit.is_file():
            return _main_checkout(folder, dotgit)
    raise LaneError(f"{start} is not inside a Git repository.")


def _main_checkout(folder: Path, dotgit: Path) -> Path:
    # A linked worktree's .git file says "gitdir: <main>/.git/worktrees/<name>", and that folder's `commondir` file
    # points back to <main>/.git. A submodule has a .git file too, but no `commondir`: it is its own main checkout.
    gitdir = Path(dotgit.read_text(encoding="utf-8").split(":", 1)[1].strip())
    gitdir = gitdir if gitdir.is_absolute() else folder / gitdir
    common = gitdir / "commondir"
    if not common.is_file():
        return folder
    return (gitdir / common.read_text(encoding="utf-8").strip()).resolve().parent


def load(root: Path | None = None) -> Config:
    root = root or find_root()
    path = root / FILE
    if not path.is_file():
        raise LaneError(f"There is no {FILE} in {root.as_posix()}. Run `lane init` there first.")
    try:
        given = tomllib.loads(read(path, "strict"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise LaneError(f"{path.as_posix()} cannot be read: {error}") from None
    return Config(root, merge(given))


def merge(given: dict) -> dict[str, dict[str, object]]:
    """The defaults overlaid with the file's values. Unknown names and wrong types are errors, never ignored."""
    problems = []
    values = {section: dict(items) for section, items in SETTINGS.items()}
    for section, items in given.items():
        if section not in SETTINGS:
            problems.append(f"unknown section [{section}]{_hint(section, SETTINGS)}")
            continue
        if not isinstance(items, dict):
            problems.append(f"{section} must be a section: [{section}]")
            continue
        for key, value in items.items():
            name = f"{section}.{key}"
            if key not in SETTINGS[section]:
                problems.append(f"unknown setting {name}{_hint(key, SETTINGS[section])}")
            elif problem := _wrong(name, value, SETTINGS[section][key]):
                problems.append(problem)
            else:
                values[section][key] = value
    if values["queue"]["mode"] not in MODES:
        problems.append(f"queue.mode must be one of: {', '.join(MODES)}")
    problems += _wrong_ports(**values["ports"])
    if problems:
        raise LaneError(f"{FILE} has errors:\n" + "\n".join(f"- {p}" for p in problems))
    return values


def _wrong(name: str, value: object, default: object) -> str:
    if name == "gate.command" and _is_words(value):
        return ""  # a list runs without a shell
    if isinstance(default, int):
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return f"{name} must be a whole number"
        if value < 1 and name in AT_LEAST_ONE:
            return f"{name} must be at least 1"
    elif isinstance(default, list):
        if not _is_words(value):
            return f"{name} must be a list of strings"
    elif not isinstance(value, str):
        return f"{name} must be a string"
    return ""


def _wrong_ports(names: list[str], first: int) -> list[str]:
    bad = [name for name in names if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)]
    problems = [f'ports.names: "{name}" cannot be the name of an environment variable' for name in bad]
    if len(set(names)) < len(names):
        problems.append("ports.names has the same name twice")
    if len(names) > PORTS_EACH:
        problems.append(f"ports.names must have at most {PORTS_EACH} names")
    if not 1024 <= first <= 65000:
        problems.append("ports.first must be between 1024 and 65000")
    return problems


def _is_words(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _hint(name: str, known) -> str:
    from difflib import get_close_matches  # only for mistakes, and this module is loaded after every tool call

    close = get_close_matches(name, list(known), n=1)
    return f" (did you mean {close[0]}?)" if close else ""
