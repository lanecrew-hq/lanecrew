"""Setting up a repository: `lane init` writes what is missing, `lane doctor` says what still stands in the way."""

from __future__ import annotations

import json
import os
import re
import shutil
from contextlib import closing
from pathlib import Path

from . import config
from .app import App
from .config import Config
from .errors import FAILED, LaneError
from .repo import Repo, github_slug
from .words import count, hang, read

TEMPLATE = """\
# Settings of lanecrew. Everything that is not here has a default:
# https://github.com/lanecrew-hq/lanecrew/blob/main/docs/configuration.md

[project]
main = {main}
# What has passed its tests is pushed to this remote. "" and mode = "local" keep everything on this computer.
remote = {remote}
# Runs in every new worktree, for example to install dependencies. "" for nothing.
setup = {setup}

[gate]
# The command that tests your project. It must fail when anything is wrong: it decides what may land.
command = {gate}

[pull_request]
# Files where a small mistake is expensive. Somebody who did not write it reviews every change to them, however small.
# For example ["src/auth/**", "migrations/**"].
review_always = []

[queue]
# github: GitHub Actions tests each batch, and the queue lands it.
# local:  this computer tests each batch with the gate command. For repositories that are not on GitHub.
# manual: people merge the pull requests, and lanecrew only follows them.
mode = {mode}
# The checks that must be green. Empty: every workflow that runs on the commit.
checks = []

[ports]
# For apps that listen on a port. Every lane has numbers of its own in these environment variables, so that several copies can
# run at the same time. For example ["PORT", "API_PORT", "TEST_PORT"]. Empty: none.
names = {ports}
"""

FIRST_RULES = """\
# Rules of this project

Every session that takes a lane gets this file with its brief, and the reviewer and the tester check the work against it. It stays
from batch to batch, so keep it short. `lane guide setup` shows how to fill it, and how to learn from each batch.

## What must never happen

Nothing here yet.

## How we work here

Nothing here yet.

## Mistakes to look for

These happen in almost every app, so look for them here too. What has gone wrong in this project belongs on the list as well.

- A late answer overwrites newer data, or lands on another item than the one that asked for it.
- A limit is checked after the work is done, or it counts items and ignores their size.
- Work that goes through everything is repeated on every click, redraw or request.
- Private data stays on the screen or in a cache after somebody has signed out or lost access.
- The keyboard cannot reach a control, or a hidden control still reacts.
- A message says more than the data shows, such as "nothing found" after a search that failed or was cut off.
- A test passes although what it checks is not there yet: it accepts a placeholder, or it looks too early.
"""

WEB_APPS = "https://github.com/lanecrew-hq/lanecrew/blob/main/docs/web-apps.md"

HOOK_LINE = 'lane hook pre-push "$@"'
HOOK = f"""\
#!/bin/sh
# Installed by lanecrew: a session that works on a lane never pushes to the main branch.
command -v lane >/dev/null 2>&1 || exit 0
exec {HOOK_LINE}
"""


def init(start: Path | None = None) -> str:
    """Write the settings and the rules, make the state folder, install the pre-push hook. Nothing that exists is overwritten."""
    root = config.find_root(start)
    path = root / config.FILE
    if path.exists():
        lines = [f"{config.FILE} exists already and stays as it is."]
    else:
        values = guess(root)
        path.write_text(proposal(root), encoding="utf-8")
        lines = [f"Wrote {path.as_posix()}. Read it once, and commit it."]
        if values["gate"]:
            lines.append(f"The gate command decides what may land. This is a guess: {values['gate']}")
        else:
            lines.append("The gate command decides what may land, and none was found: set it under [gate].")
        if values["ports"]:
            lines.append(f"This may be a web app, so every lane has a port number of its own, in PORT. How to use it: {WEB_APPS}")
    if not (rules := root / config.RULES).exists():
        rules.write_text(FIRST_RULES, encoding="utf-8")
        lines.append(f"Wrote {config.RULES}, which every lane gets with its brief. Commit it too.")
    with closing(App(root, session="")) as app:
        if app.repo.remote and app.cfg.queue.mode != "manual":
            tried = 'To try it without that: remote = "" and mode = "local".'
            lines.append(f"When work has passed its tests, {app.repo.landing_place()}. {tried}")
        lines.append(f"The state of a batch lives in {app.cfg.state.as_posix()}, which Git ignores.")
        lines.append(install_pre_push(app.repo))
    lines.append("Next: `/lanecrew:setup` in Claude Code fits all of it to your project, with a few questions.")
    lines.append("By hand: `lane assess` tries setup and tests in new copies of the project, and `lane doctor` checks the rest.")
    return "\n".join(lines)


def proposal(root: Path) -> str:
    """The settings that fit this repository, as the text of lanecrew.toml."""
    return TEMPLATE.format(**{key: json.dumps(value) for key, value in guess(root).items()})


def guess(root: Path) -> dict[str, str | list[str]]:
    """Settings that fit this repository, as far as its files tell."""
    repo = Repo(Config(root, config.merge({})))
    remotes = repo.git("remote").split()
    remote = "origin" if "origin" in remotes or not remotes else remotes[0]
    main = repo.attempt("symbolic-ref", "--short", f"refs/remotes/{remote}/HEAD").stdout.strip().removeprefix(f"{remote}/")
    if not main:
        named = [name for name in ("main", "master") if repo.rev(f"refs/heads/{name}")]
        main = named[0] if named else repo.attempt("symbolic-ref", "--short", "HEAD").stdout.strip() or "main"
    host, _ = github_slug(repo.attempt("remote", "get-url", remote).stdout.strip())
    setup, gate = guess_commands(root)
    mode = "github" if "github" in host else "local"
    ports = ["PORT"] if {"dev", "start", "serve"} & set(_scripts(root / "package.json")) else []
    return {"main": main, "remote": remote, "setup": setup, "gate": gate, "mode": mode, "ports": ports}


def guess_commands(root: Path) -> tuple[str, str]:
    """(setup command, gate command) from the build files in the main folder. One that says how to test goes first."""
    found = list(_known_builds(root))
    return next((commands for commands in found if commands[1]), found[0] if found else ("", ""))


def _scripts(path: Path) -> dict:
    """The scripts in a package.json or a composer.json, or {}."""
    try:
        return dict(json.loads(path.read_text(encoding="utf-8")).get("scripts", {}))
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def _known_builds(root: Path):
    def has(pattern: str) -> bool:
        return any(root.glob(pattern))

    here = ".\\" if os.name == "nt" else "./"
    if has("package.json"):
        tested = "test" in _scripts(root / "package.json")
        if has("pnpm-lock.yaml"):
            yield "pnpm install --frozen-lockfile", "pnpm test" if tested else ""
        elif has("yarn.lock"):
            yield "yarn install --frozen-lockfile", "yarn test" if tested else ""
        elif has("bun.lock*"):
            yield "bun install --frozen-lockfile", "bun run test" if tested else ""
        else:
            yield "npm ci" if has("package-lock.json") else "npm install", "npm test" if tested else ""
    if has("composer.json"):
        phpunit = "composer exec phpunit" if has("phpunit.xml*") else ""
        yield "composer install", "composer test" if "test" in _scripts(root / "composer.json") else phpunit
    if has("uv.lock"):
        yield "uv sync", "uv run pytest"
    if has("pyproject.toml") or has("setup.py") or has("pytest.ini"):
        yield "", "python -m pytest"
    if has("Cargo.toml"):
        yield "", "cargo test"
    if has("go.mod"):
        yield "", "go test ./..."
    if has("gradlew"):
        yield "", f"{here}gradlew check"
    if has("pom.xml"):
        yield "", f"{f'{here}mvnw' if has('mvnw') else 'mvn'} -B verify"
    if has("*.sln*"):
        yield "", "dotnet test"
    if has("Makefile") and re.search(r"(?m)^test\s*:", (root / "Makefile").read_text(encoding="utf-8", errors="replace")):
        yield "", "make test"


def install_pre_push(repo: Repo) -> str:
    """Install Git's pre-push hook, unless the project has its own way with hooks."""
    path = _pre_push_path(repo)
    add = f"Add this line to it, so that a session cannot push to {repo.cfg.project.main}: {HOOK_LINE} || exit 1"
    if path.exists():
        if _calls_lanecrew(path):
            return "The pre-push hook is installed."
        return f"You have a pre-push hook already ({path.as_posix()}). {add}"
    if repo.attempt("config", "core.hooksPath").stdout.strip():
        return f"Your hooks are managed in {path.parent.as_posix()}. Make a pre-push hook there. {add}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(HOOK, encoding="utf-8", newline="\n")
    path.chmod(0o755)
    return f"Installed the pre-push hook: a session that works on a lane cannot push to {repo.cfg.project.main}."


def _pre_push_path(repo: Repo) -> Path:
    return repo.root / repo.git("rev-parse", "--git-path", "hooks").strip() / "pre-push"


def _calls_lanecrew(path: Path) -> bool:
    return path.is_file() and "lane hook pre-push" in path.read_text(encoding="utf-8", errors="replace")


def not_pushed(repo: Repo) -> str:
    """A warning when the main branch has commits here that lanes will not see, or ""."""
    main, remote, (ahead, _) = repo.cfg.project.main, repo.remote, repo.apart()
    text = f"{main} is {count(ahead, 'commit')} ahead of {remote}, and lanes start from what {remote} has"
    return f"{text}. To push it: git push {remote} {main}" if ahead else ""


# ---- lane doctor -------------------------------------------------------------------------------------------------------


def marked(level: str, text: str) -> str:
    """A finding for people: "ok", "note", or "fix" for what has to change."""
    mark = {"ok": "ok   ", "fix": "FIX  ", "note": "note "}[level]
    return mark + hang(text, len(mark))


def doctor(start: Path | None = None) -> tuple[int, str]:
    """Check everything a batch needs. Returns the exit code and one line for each check."""
    with closing(App(config.find_root(start), session="")) as app:
        found = [*_check_tools(app), *_check_project(app)]
        if app.cfg.queue.mode != "local":
            found += check_github(app)
        found += _check_session_side(app)
    lines = [marked(level, text) for level, text in found]
    broken = sum(1 for level, _ in found if level == "fix")
    lines.append(f"\n{count(broken, 'thing')} to fix." if broken else "\nReady for a batch.")
    return (FAILED if broken else 0), "\n".join(lines)


def _check_tools(app: App):
    version = tuple(int(number) for number in re.findall(r"\d+", app.repo.git("version"))[:2])
    if version >= (2, 38):
        yield "ok", "Git is new enough"
    else:
        yield "fix", f"Git {'.'.join(map(str, version))} is too old: the queue needs 2.38 or newer"
    names = [name for name in ("user.name", "user.email") if not app.repo.attempt("config", name).stdout.strip()]
    if names:
        yield "fix", f"Git does not know who commits: set {' and '.join(names)} with `git config`"
    if shutil.which("lane"):
        yield "ok", "`lane` is on the PATH, so hooks and sessions find it"
    else:
        yield "fix", "`lane` is not on the PATH: hooks and sessions will not find it"


def _check_project(app: App):
    main = app.cfg.project.main
    if app.repo.rev(app.repo.main_ref):
        yield "ok", f"The main branch is {app.repo.main_name}. When work has passed its tests, {app.repo.landing_place()}"
    else:
        yield "fix", f"There is no branch {main}{f' on {app.repo.remote}' if app.repo.remote else ''}: see [project] main and remote"
    if warning := not_pushed(app.repo):
        yield "note", warning
    if app.cfg.gate.command:
        yield "ok", f"The gate command is: {app.cfg.gate.command}"
    elif app.cfg.queue.mode == "local":
        yield "fix", "No gate command is set, and in local mode it is the only test: see [gate] command"
    else:
        yield "note", "No gate command is set, so lanes are only tested by the queue: see [gate] command"
    if (rules := app.cfg.root / config.RULES).is_file() and read(rules).split() != FIRST_RULES.split():
        yield "ok", f"{config.RULES} has the rules of this project"
    else:
        text = "says nothing about this project yet: `/lanecrew:setup` in Claude Code fills it, with a few questions"
        yield "note", f"{config.RULES} {text}"
    if names := app.cfg.ports.names:
        yield "ok", f"Every lane has port numbers of its own, from {app.cfg.ports.first} on: {', '.join(names)}"
    if _calls_lanecrew(_pre_push_path(app.repo)):
        yield "ok", "The pre-push hook is installed"
    else:
        yield "note", f"No pre-push hook stops a session from pushing to {main}: run `lane init`"


def check_github(app: App):
    if not shutil.which("gh"):
        yield "fix", "The GitHub command line tool `gh` is missing: https://cli.github.com"
        return
    try:
        repository = app.forge.api("")
        protected = app.forge.api(f"branches/{app.cfg.project.main}").get("protected")
    except LaneError as error:
        yield "fix", f"{error} (is `gh auth status` fine?)"
        return
    slug, now = app.forge.slug, repository.get("full_name", app.forge.slug)
    if now.lower() != slug.lower():  # reading still works under the old name, and writing does not
        yield "fix", f"{slug} is called {now} now. Give Git its new address: git remote set-url {app.repo.remote} <address>"
    may_push = repository.get("permissions", {}).get("push")
    yield ("ok", f"`gh` can write to {now}") if may_push else ("fix", f"Your `gh` login cannot write to {now}")
    if app.cfg.queue.mode != "github":
        return
    if protected:
        yield (
            "note",
            f"{app.cfg.project.main} is protected: the account that runs the conductor must be allowed to push to it, and the queue "
            "makes merge commits without a signature, so neither signed commits nor a linear history may be required. "
            'With [queue] mode = "manual" people merge, and every rule can stay',
        )
    folder = app.cfg.root / ".github" / "workflows"
    texts = [path.read_text(encoding="utf-8", errors="replace") for path in folder.glob("*.y*ml")] if folder.is_dir() else []
    if running := sum(map(runs_on_queue, texts)):
        yield "ok", "A workflow runs on queue branches"
        if running > 1 and not app.cfg.queue.checks:
            text = f"{running} workflows run on queue branches, and [queue] checks is empty: when one of them does not start, the"
            yield "note", f"{text} queue lands what the others have passed. Name there the jobs that must be green"
    elif app.cfg.queue.checks:
        names = ", ".join(app.cfg.queue.checks)
        yield "note", f"No GitHub workflow runs on queue branches, so another CI system has to report there: {names}"
    else:
        yield "fix", 'No workflow runs on queue branches, so nothing would be tested. Add: on: push: branches: ["queue/**"]'


def runs_on_queue(workflow: str) -> bool:
    """Whether a push to a queue branch starts a workflow. This knows the usual ways to write `on:`, and is no YAML reader."""
    text = re.sub(r"(?m)(^|\s)#.*$", "", workflow)
    events = re.search(r"""(?m)^["']?on["']?[ \t]*:(.*(?:\n(?:[ \t-].*)?)*)""", text)
    push = re.search(r"""(?<![\w-])push(?![\w-])["']?\s*(:?)(.*)""", events.group(1), re.DOTALL) if events else None
    if not push or not push.group(1):
        return push is not None  # it is only named, so every push counts
    limits = {}
    for key, value in re.findall(r"""([\w-]+)["']?\s*:(.*?)(?=[\w-]+["']?\s*:|\Z)""", push.group(2), re.DOTALL):
        if not re.fullmatch(r"(branches|tags|paths)(-ignore)?", key):
            break  # the next event
        limits[key] = re.split(r"""[\s,"'\[\]{}]+""", value)

    def covers(names: list[str]) -> bool:
        return any(name.startswith("queue/") or name in ("**", "*/**") for name in names)

    if "branches" in limits:
        return covers(limits["branches"])
    return not covers(limits["branches-ignore"]) if "branches-ignore" in limits else not {"tags", "tags-ignore"} & set(limits)


def _check_session_side(app: App):
    if app.cfg.path("hooks-seen").exists():
        yield "ok", "The Claude Code hooks work here"
    else:
        text = "The Claude Code hooks have not run here yet: install the plugin, then start a new session. (Without them, a"
        yield "note", f"{text} message waits for the next `lane` command of its lane, and nobody is reminded or held back.)"
    if app.conductor_runs():
        yield "ok", "The conductor is running"
    else:
        yield "note", "The conductor is not running: start `lane conductor` in a terminal when you start a batch"
