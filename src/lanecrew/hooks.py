"""What runs inside Claude Code's hooks, and in Git's pre-push hook.

The hooks only act for sessions that take part in a batch; every other session passes through untouched. They also never
stand in the way: when one fails, it writes to logs/hooks.log and lets the session go on.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
import time
from contextlib import closing
from pathlib import Path

from . import config, inbox, jobs, lanes, scheduler
from .app import App, current_session
from .errors import LaneError

ONLY_THE_QUEUE = "lanecrew: only the merge queue lands work on {main}. When your lane is ready, run `lane queue`."


def main(words: list[str]) -> int:
    """`lane hook <name>`: read what Claude Code or Git sends, and answer in its format."""
    name = words[0] if words else ""
    try:
        if name == "pre-push":
            return pre_push(sys.stdin.read())
        if name == "queue-check":
            with closing(App(session="")) as app:
                jobs.queue_check(app.cfg, app.store, app.repo, words[1])
            return 0
        handler = HANDLERS.get(name)
        if not handler:
            raise LaneError(f"There is no hook {name!r}.")
        data = json.loads(sys.stdin.buffer.read().decode("utf-8", errors="replace") or "{}")
        session = os.environ.get("LANECREW_SESSION") or data.get("session_id", "")
        if not session or not (app := _app(Path(data.get("cwd") or "."))):
            return 0
        with closing(app):
            answer = handler(app, session, data)
        if answer:
            print(json.dumps(answer))
        return 0
    except Exception:
        _log(name)
        return 1 if name == "queue-check" else 0


def _app(start: Path) -> App | None:
    """The batch this folder belongs to, or None when the project does not use lanecrew or never started a batch."""
    try:
        root = config.find_root(start)
        if not (root / config.FILE).is_file():
            return None
        if not config.load(root).path("state.db").is_file():
            return None
        return App(root, session="")
    except LaneError:
        return None


def _log(name: str) -> None:
    import traceback  # it takes longer to load than all the rest, and the hooks run after every tool call

    text = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {name}\n{traceback.format_exc()}\n"
    try:
        path = config.load().path("logs", "hooks.log")
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as file:
            file.write(text)
    except (LaneError, OSError):
        print(text, file=sys.stderr)


def takes_part(app: App, session: str) -> bool:
    return bool(session) and (app.store.get("orchestrator") == session or lanes.last_run(app.store, session) is not None)


# ---- Claude Code ---------------------------------------------------------------------------------------------------------


def post_tool(app: App, session: str, data: dict) -> dict | None:
    """After a tool call: show that the session is alive, and hand it messages that came in."""
    app.cfg.path("hooks-seen").touch()
    mine = lanes.held(app.store, session)
    if not mine:
        return None
    jobs.beat(app.cfg, session, from_hook=True)
    if data.get("agent_id"):  # a subagent's tool call: the message would reach the subagent instead of the session
        return None
    messages = inbox.take_messages(app.store, mine.lane)
    if not messages:
        return None
    return _context("PostToolUse", f"[lanecrew] Message for {mine.lane}:\n" + "\n".join(messages))


def guard(app: App, session: str, data: dict) -> dict | None:
    """Before a tool call: keep a session that takes part in a batch from going around the queue."""
    if not takes_part(app, session):
        return None
    main_branch = app.cfg.project.main
    if data.get("tool_name", "").endswith("merge_pull_request"):
        reason = ONLY_THE_QUEUE.format(main=main_branch)
    else:
        command = (data.get("tool_input") or {}).get("command", "")
        reason = refusal(command, main_branch, app.cfg.queue.label)
    if not reason:
        return None
    decision = {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}
    return {"hookSpecificOutput": decision}


def session_start(app: App, session: str, data: dict) -> dict | None:
    """After a restart or a compaction: remind the session what it holds and what comes next."""
    from . import worker  # not needed by the hooks that run after every tool call

    if not scheduler.started(app.store) or not takes_part(app, session):
        return None
    app.session = session
    guide = "orchestrator" if app.store.get("orchestrator") == session else "worker"
    text = f"[lanecrew] {worker.next_step(app)}\nIf your memory of the rules is gone, read `lane guide {guide}` again."
    return _context("SessionStart", text)


def stop(app: App, session: str, data: dict) -> dict | None:
    """When a session wants to stop: remind it once if its lane would then sit still with nothing left to wake it."""
    if data.get("stop_hook_active") or not scheduler.started(app.store):
        return None
    tasks = data.get("background_tasks") or []
    if any(_will_end(task) for task in tasks) or jobs.running(app.store, session):
        return None
    if mine := lanes.held(app.store, session):
        reason = (
            f"You still hold lane {mine.lane}, and nothing is running that would wake you. Go on with it (`lane next` says "
            "how), or let it go: `lane ask --pause` when you need an answer, `lane handover` when your context is full."
        )
    elif app.store.get("orchestrator") == session:
        reason = "The batch is still running. Start `lane inbox --wait` in the background before you stop, so that events wake you."
    elif _waits_for_its_lane(app, session):
        reason = "Start `lane work` in the background before you stop. It wakes you when your lane has landed or needs you."
    else:
        return None
    return {"decision": "block", "reason": f"[lanecrew] {reason}"}


def _will_end(task: dict) -> bool:
    """Whether a background task wakes the session one day. The app of a lane runs until the session lets go of the lane."""
    return task.get("status", "running") == "running" and not re.search(r"\blane serve\b", task.get("command") or "")


def notification(app: App, session: str, data: dict) -> None:
    """A session that waits for a permission stands still until a person looks at it, so tell someone."""
    mine = lanes.held(app.store, session)
    if mine and data.get("notification_type") == "permission_prompt":
        text = f"{mine.lane}: its session {session} waits for a permission. Only a person can give it, in that session."
        if said := str(data.get("message") or "").strip():
            text += f"\n  {said}"
        inbox.raise_event(app.store, f"permission-{mine.run}", text, urgent=True, every=600)


def _waits_for_its_lane(app: App, session: str) -> bool:
    run = lanes.last_run(app.store, session)
    if not run or run["outcome"] not in (lanes.QUEUED, lanes.PAUSED):
        return False
    row = lanes.get(app.store, run["lane"])
    return row["run"] == run["id"] and row["state"] != lanes.DONE


def _context(event: str, text: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


HANDLERS = {
    "post-tool": post_tool,
    "guard": guard,
    "session-start": session_start,
    "stop": stop,
    "notification": notification,
}


# ---- reading a shell command -------------------------------------------------------------------------------------------


def refusal(command: str, main_branch: str, label: str) -> str:
    """Why a session in a batch may not run this command, or "". This catches mistakes, not someone who means to cheat."""
    for words in simple_commands(command):
        if words[0] == "lane" and "--" in words[:-1]:
            words = words[words.index("--") + 1 :]  # lane run -- <command>
        program = re.split(r"[/\\]", words[0])[-1].lower().removesuffix(".exe")
        rest = words[1:]
        if program in ("bash", "sh", "zsh", "pwsh", "powershell", "cmd", "eval"):
            for word in rest:
                if " " in word and (found := refusal(word, main_branch, label)):
                    return found
        elif program == "gh" and _merges(rest):
            return ONLY_THE_QUEUE.format(main=main_branch)
        elif program == "gh" and label.lower() in _labels(rest):
            return f"lanecrew: the label {label} is set by `lane queue`, which checks first that the pull request is ready."
        elif program == "git" and "push" in rest:
            pushed = rest[rest.index("push") + 1 :]
            if {"--dry-run", "-n"} & set(pushed):
                continue
            if "--no-verify" in pushed:
                return "lanecrew: push without --no-verify. If the hook refuses the push, that is on purpose."
            targets = {word.lstrip("+").split(":")[-1].removeprefix("refs/heads/") for word in pushed if word[:1] != "-"}
            if main_branch in targets or {"--all", "--mirror"} & set(pushed):
                return ONLY_THE_QUEUE.format(main=main_branch)
    return ""


def _merges(words: list[str]) -> bool:
    """Whether a `gh` command merges a pull request. Asking whether one is merged is the same call, without PUT."""
    what, text = _subcommand(words), " ".join(words)
    if what[:1] != ["api"]:
        return what == ["pr", "merge"]
    puts = re.search(r"pulls/[^/\s]+/merge\b", text) and re.search(r"(?i)(^|\s)(-X|--method)[\s=]*PUT\b", text)
    return bool(puts or re.search(r"mergePullRequest|enablePullRequestAutoMerge", text))


def _subcommand(words: list[str]) -> list[str]:
    """The first two words of a `gh` command that are no options: `gh -R owner/name pr merge 12` is a merge too."""
    found, before = [], ""
    for word in words:
        if not word.startswith("-") and before not in ("-R", "--repo"):
            found.append(word)
        before = word
    return found[:2]


def _labels(words: list[str]) -> set[str]:
    """The labels that a `gh` command gives to something, in small letters, because GitHub makes no difference."""
    options = ("--label", "-l") if _subcommand(words) in (["pr", "create"], ["pr", "new"]) else ("--add-label",)
    found = []
    for word, after in zip(words, [*words[1:], ""], strict=True):
        name, equals, value = word.partition("=")
        if name in options:
            found += (value if equals else after).split(",")
    return {name.strip().lower() for name in found}


def simple_commands(command: str) -> list[list[str]]:
    """The separate commands of a shell line, each as a list of words, without leading VAR=value parts."""
    lexer = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:  # a quote without its partner
        words = command.split()
    found: list[list[str]] = [[]]
    for word in words:
        if word and set(word) <= set("();<>|&"):
            found.append([])
        elif found[-1] or not re.match(r"[A-Za-z_]\w*=", word):
            found[-1].append(word)
    return [words for words in found if words]


# ---- Git -----------------------------------------------------------------------------------------------------------------


def pre_push(lines: str) -> int:
    """Git's own hook: a session in a batch never pushes to the main branch, however the command was written."""
    session = current_session()
    if not session or os.environ.get("LANECREW_LANDING") or not (app := _app(Path.cwd())):
        return 0
    with closing(app):
        if not takes_part(app, session):
            return 0
    target = f"refs/heads/{app.cfg.project.main}"
    if any(line.split()[2:3] == [target] for line in lines.splitlines()):
        print(ONLY_THE_QUEUE.format(main=app.cfg.project.main), file=sys.stderr)
        return 1
    return 0
