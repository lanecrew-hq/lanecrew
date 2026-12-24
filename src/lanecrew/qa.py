"""An independent tester for a lane: tests before the code, and a check of the finished work against the brief.

A session that writes both the code and its tests has the same misunderstanding in both. A lane with `qa = true` therefore gets a
tester, a fresh agent that knows the brief but not the worker's plan. `ask` makes the text that the worker hands to it, and `done`
takes its report. What can be checked is not believed: the tests are run here, and have to fail before the work and pass after it.
"""

from __future__ import annotations

import re
from pathlib import Path
from textwrap import shorten

from . import config, inbox, integrity, jobs, lanes, ports
from . import plan as plans
from .app import App
from .config import Config
from .errors import LaneError
from .lanes import Held
from .repo import Repo
from .store import Store
from .words import count, read

# The kinds of receipts: a tester was asked for something; new tests were seen failing; tests are accepted; work was checked.
ASKED, SEEN, TESTS, CHECKED = "qa-asked", "qa-seen", "qa-tests", "qa-checked"
JOBS = {
    "design": "write the tests, before there is any code",
    "verify": "check the finished work against the brief",
    "amend": "decide whether the tests have to change",
}
MINUTES = 9  # an agent can wait ten minutes for a command, not longer
NO_SUCH_COMMAND = (126, jobs.NOT_STARTED, 9009)

# What is read in a report. Agents like to write such a line as a list entry, in bold, or with a few words in brackets.
START, COLON = r"(?im)^[ \t>*_#-]*(?:\d+[.)][ \t*_]*)?", r"(?:[ \t*_]*\([^)\n]*\))?[ \t*_]*:[ \t*_`]*"
CRITERION = re.compile(rf"{START}criterion[ \t]+(\d+){COLON}(\S.*)$")
VERDICT = re.compile(r"(?i)(pass|fail|not[ -]tested|untested)(?:e?s|ed)?\b[\s*_`:.,;–—-]*(.*)")
FAULT = re.compile(rf"{START}faults?(?:[ \t]+\d+)?{COLON}(\S.*)$")
COMMAND = re.compile(rf"{START}command{COLON}([^`\n]*)")
NONE = re.compile(r"(?i)(none|nothing|no|no (new |other )?faults?|n/a)( (found|known|observed|seen|noticed|to report))?\s*($|[.,;:!(–—-])")


def last(store: Store, kind: str, lane: str) -> dict:
    """A lane's newest receipt of this kind, with its commit and its outcome, or {}."""
    for row, data in jobs.lane_receipts(store, kind, lane):
        return {**data, "id": row["id"], "head": row["head"], "ok": bool(row["ok"])}
    return {}


def wanted(cfg: Config, lane: str) -> bool:
    """Whether the plan gives this lane a tester."""
    planned = plans.load(cfg).lane(lane)
    return bool(planned and planned.qa)


def altered(repo: Repo, tests: dict, head: str) -> list[str]:
    """The tester's files that somebody else has changed since. What came in with the main branch does not count."""
    if not tests or not repo.rev(tests["head"]):
        return tests.get("files", [])
    base, expected = repo.base(head), tests["head"]
    if base and not repo.is_ancestor(base, expected):
        expected = repo.merged(expected, base)
    then, now = repo.blobs(expected, tests["files"]), repo.blobs(head, tests["files"])
    return [path for path in tests["files"] if then.get(path) != now.get(path)]


def _criteria(app: App, lane: str) -> list[str]:
    """What the lane is judged by. A brief can lose its list while the lane is under way."""
    if problem := plans.brief_problem(app.cfg, lane):
        where = plans.brief_path(app.cfg, lane).as_posix()
        raise LaneError(f"There is nothing to judge {lane} by, because its brief {problem}: {where}. Tell the orchestrator.")
    return plans.criteria(app.cfg, lane)


# ---- asking a tester ---------------------------------------------------------------------------------------------------


def ask(app: App, mine: Held, mode: str, why: str = "", names: str = "") -> str:
    """Begin a tester's job, and return what the worker hands to it."""
    cfg, store, repo, lane = app.cfg, app.store, app.repo, mine.lane
    folder = repo.worktree(lane)
    if dirty := repo.dirty(folder):
        raise LaneError(f"Commit first: the tester works on your last commit, and {count(len(dirty), 'changed file')} would be missing.")
    head, tests, before = repo.rev("HEAD", cwd=folder), last(store, TESTS, lane), last(store, CHECKED, lane)
    if refusal := _too_early(app, lane, mode, head, tests, why):
        raise LaneError(refusal)
    criteria, planned = _criteria(app, lane), plans.load(cfg).lane(lane)
    open_since = _open_request(store, lane, mode, head, criteria)
    lines = [
        f"You are the independent tester of the lane {lane} in this repository. Run `lane guide tester` first, and follow it.",
        f"Your job this time is {mode}: {JOBS[mode]}.",
        "",
        f"Worktree: {folder.as_posix()} (branch {cfg.branch(lane)}, commit {head[:10]}). Work only there.",
        f"Main branch: {repo.main_name}",
        f"Brief: {plans.brief_path(cfg, lane).as_posix()}",
    ]
    if (rules := cfg.root / config.RULES).is_file():
        lines.append(f"Rules of this project: {rules.as_posix()}")
    if (common := cfg.path("briefs", "COMMON.md")).is_file():
        lines.append(f"What holds for every lane of this batch: {common.as_posix()}")
    if planned and planned.owns:
        lines.append(f"Files of this lane: {', '.join(planned.owns)}")
    if numbers := ports.text(cfg, store, lane):
        lines.append(f"Port numbers of this lane, for commands that go through `lane run` and `lane serve`: {numbers}")
    if names:
        lines.append(f"Names that the code will have: {names}")
    if tests:
        lines.append(f"Test plan: {tests['report']}")
        lines.append(
            f"Its tests: {', '.join(tests['files']) or 'none'}" + (f"  (run them with: {tests['command']})" * bool(tests["command"]))
        )
    if mode == "design" and open_since and open_since["head"] != head:
        lines.append(f"A tester before you began this and is gone. See what it left: git log {open_since['head'][:10]}..HEAD")
    if mode == "verify" and before:
        lines.append(f"Checked before: {before['report']}, at commit {before['head'][:10]}")
    if mode == "amend":
        lines.append(f"What the worker says: {why}")
        if names := altered(repo, tests, head):
            lines.append(f"Changed by somebody else: {', '.join(names)}  (see: git diff {tests['head'][:10]} HEAD -- <file>)")
    lines += [f"Your report: {_begin(app, lane, mode, head, criteria, open_since)}", "", "The acceptance criteria, by number:"]
    lines += [f"{number}. {text}" for number, text in enumerate(criteria, 1)]
    return (
        "Give the text below the line to a new `lanecrew:tester` agent, word for word, and add nothing. (Without the plugin: to a "
        "general-purpose agent.) Change nothing in the worktree until it has answered. Then run `lane next`.\n----\n"
    ) + "\n".join(lines)


def _too_early(app: App, lane: str, mode: str, head: str, tests: dict, why: str) -> str:
    """Why a tester cannot do this now, or ""."""
    if mode == "design":
        files = ", ".join(tests.get("files", ())) or "a plan for tests by hand"
        return f'{lane} has its tests already: {files}. If one of them is wrong: lane qa amend "<why>"' if tests else ""
    if mode == "amend":
        if not tests:
            return "No tester has written tests for this lane, so there is nothing to amend."
        return "" if why else 'Say what is wrong with the test: lane qa amend "<why>"'
    if not tests and wanted(app.cfg, lane):
        return "The tests come first, before there is any code: run `lane qa design`."
    if names := altered(app.repo, tests, head):
        return _altered_text(tests, names)
    receipt = jobs.latest_receipt(app.store, "gate", head)
    if app.cfg.gate.command and not (receipt and receipt["ok"]):
        return "First run `lane gate`: a tester looks only at a commit that passes the project's own checks."
    return ""


def _altered_text(tests: dict, names: list[str]) -> str:
    return (
        f"these files belong to the lane's tester, and somebody else has changed them: {', '.join(names)}. Undo that (see: "
        f"git diff {tests['head'][:10]} HEAD -- <file>) and commit it. Or, when it has to be so, let a tester decide: "
        'lane qa amend "<why>"'
    )


def _open_request(store: Store, lane: str, mode: str, head: str, criteria: list[str]) -> dict:
    """The same request from before, when its tester is gone and a new one has to finish the job. Otherwise {}."""
    asked = last(store, ASKED, lane)
    if not asked or asked["ok"] or asked["mode"] != mode:
        return {}
    same = mode == "design" or (mode == "verify" and (asked["head"], asked.get("criteria")) == (head, criteria))
    return asked if same else {}


def _begin(app: App, lane: str, mode: str, head: str, criteria: list[str], open_since: dict) -> str:
    """Write down that a report is expected, and where."""
    if open_since:
        return open_since["report"]
    number = sum(1 for _ in jobs.lane_receipts(app.store, ASKED, lane)) + 1
    report = app.cfg.path("qa", f"{lane}-{number}-{mode}.md")
    report.parent.mkdir(parents=True, exist_ok=True)
    data = {"lane": lane, "mode": mode, "report": report.as_posix(), "criteria": criteria}
    jobs.keep_receipt(app.store, ASKED, head, "", False, data)
    app.store.note(f"a tester is asked to {JOBS[mode]}", lane)
    return report.as_posix()


# ---- taking its report -------------------------------------------------------------------------------------------------


def done(app: App, mine: Held, because: str = "") -> str:
    """The tester's last step. Raises with everything that is still missing."""
    asked = last(app.store, ASKED, mine.lane)
    if not asked or asked["ok"]:
        raise LaneError("No report is expected now. `lane qa design`, `lane qa verify` or `lane qa amend` ask a tester for one.")
    report = Path(asked["report"])
    if not report.is_file():
        raise LaneError(f"Write your report first: {report.as_posix()}")
    text = read(report)
    head = app.repo.rev("HEAD", cwd=app.repo.worktree(mine.lane))
    if asked["mode"] == "verify":
        answer = _take_check(app, mine, asked, head, text)
    else:
        answer = _take_tests(app, mine, asked, head, text, because)
    app.store.run("UPDATE receipts SET ok = 1 WHERE id = ?", asked["id"])
    return answer


def _take_tests(app: App, mine: Held, asked: dict, head: str, text: str, because: str) -> str:
    """Tests before the code, or what a tester makes of them later."""
    lane, repo, first = mine.lane, app.repo, asked["mode"] == "design"
    before = last(app.store, TESTS, lane)
    files = _own_files(repo, asked["head"], head, before, first)
    line = COMMAND.search(text)
    command = line.group(1).strip() if line else ""
    found = _not_committed(repo, lane)
    if first:
        named = {int(number) for number, _ in CRITERION.findall(text)}
        found += [
            f"no line `Criterion {number}: <the tests for it, or how to check it by hand>` for: {_first_line(criterion)}"
            for number, criterion in enumerate(_criteria(app, lane), 1)
            if number not in named
        ]
        if not command:
            found.append("no line `Command: <what runs your tests and no others>`, or `Command: none` if no program can test this")
        elif not files and not _by_hand(command):
            found.append("no test is committed yet, in a file of its own")
    _refuse(found)
    command = "" if _by_hand(command) else command or before.get("command", "")
    if not first and (files, command) == (before["files"], before["command"]) and not altered(repo, before, head):
        app.store.note("the tester leaves the tests as they are", lane)
        return f"The tests stay as they are. The worker reads why in {asked['report']}."
    log = _first_run(app, mine, head, command, because, first) if command and command != before.get("command") else ""
    data = {"lane": lane, "files": files, "command": command, "report": asked["report"], "log": log, "because": because}
    jobs.keep_receipt(app.store, TESTS, head, repo.tree(head), True, data)
    app.store.note(f"tests of the tester in {', '.join(files) or 'no file, only by hand'}", lane)
    return f"Accepted: {count(len(files), 'file')} with tests at {head[:10]}. From now on only a tester changes them."


def _own_files(repo: Repo, since: str, head: str, before: dict, first: bool) -> list[str]:
    """The tester's files: tests that changed while it was at work, and those it had. What came from the main branch is not its own."""
    changed = repo.changed(since, head)
    touched = {path: status for path, status in repo.changed(repo.main_ref, head).items() if path in changed}
    own = [path for path in touched if integrity.TEST_PATH.search(path)]
    if first and not own:  # this project has another way to name its tests
        own = [path for path, status in touched.items() if status == "A"]
    return sorted(repo.blobs(head, [*own, *before.get("files", ())]))


def _first_run(app: App, mine: Held, head: str, command: str, because: str, must_fail: bool) -> str:
    """Run the tests as the report says. When they fail, the tester has to say that it is for the right reason. Returns the log."""
    seen = last(app.store, SEEN, mine.lane)
    if because and seen and (seen["head"], seen["command"]) == (head, command):
        return seen["log"]
    result = _run(app, mine, command)
    how = jobs.report(result, "Your tests")
    if result.code == 0 and must_fail:
        raise LaneError(
            f"Not accepted: these tests pass although the work is not done, so they say nothing about it. {how}\n"
            "Test what is missing. If the work is there already, tell the worker: this step was too late, and it has to ask the "
            "orchestrator how to go on."
        )
    if result.code in (*NO_SUCH_COMMAND, jobs.TIMED_OUT):
        raise LaneError(f"Not accepted: the command has to run your tests, within {MINUTES} minutes. {how}")
    if result.code:
        jobs.keep_receipt(app.store, SEEN, head, "", False, {"lane": mine.lane, "command": command, "log": result.log.as_posix()})
        raise LaneError(
            f"{how}\n----\nTests have to fail as long as the work is missing. Read how: is that the only reason? Then finish with\n"
            '  lane qa done --because "<what is missing>"\n'
            "Otherwise repair the tests or the command, commit, and run `lane qa done` again."
        )
    return result.log.as_posix()


def _take_check(app: App, mine: Held, asked: dict, head: str, text: str) -> str:
    """A verdict on every criterion, for exactly the commit and the criteria that were to be checked."""
    store, lane = app.store, mine.lane
    tests, criteria = last(store, TESTS, lane), _criteria(app, lane)
    if head != asked["head"] or criteria != asked.get("criteria"):
        what = "The branch has a new commit" if head != asked["head"] else "The acceptance criteria have changed"
        raise LaneError(f"{what} since this check began, so it does not count. The worker asks again: `lane qa verify`.")
    found, failed, untested, judged = _not_committed(app.repo, lane), [], [], set()
    for number, words in CRITERION.findall(text):
        verdict = VERDICT.match(words)
        if not verdict or not verdict.group(2).strip():
            found.append(f"criterion {number} needs `pass`, `fail` or `not tested`, and on the same line what shows it")
            continue
        judged.add(int(number))
        kind = verdict.group(1).lower()
        if kind != "pass":
            (failed if kind == "fail" else untested).append(f"criterion {number}: {verdict.group(2).strip()}")
    if not (faults := FAULT.findall(text)):
        found.append("no line `Fault: <what this change breaks, and how to repeat it>`, or `Fault: none`")
    failed += [words.strip() for words in faults if not NONE.match(words)]
    for number, criterion in enumerate(criteria, 1):
        if number not in judged and not any(f"criterion {number} " in entry for entry in found):
            found.append(f"no line `Criterion {number}: pass | fail | not tested - <what shows it>` for: {_first_line(criterion)}")
    _refuse(found)
    log = ""
    if tests and tests["command"]:
        result = _run(app, mine, tests["command"])
        log = result.log.as_posix()
        if result.code and not failed:
            raise LaneError(f"Not accepted: by your report nothing fails. {jobs.report(result, 'But the tests')}")
    data = {"lane": lane, "report": asked["report"], "log": log, "criteria": criteria, "tests": tests.get("id")}
    data |= {"failed": failed, "untested": untested}
    jobs.keep_receipt(store, CHECKED, head, app.repo.tree(head), not failed, data)
    store.note(f"checked by the tester: {verdict_text(data)}", lane)
    if untested:
        event = (
            f"{lane}: its tester could not check everything. {'; '.join(untested)}\nIts report: {asked['report']}\n"
            f"The lane goes on. `lane show {lane}` has the worker's evidence as soon as there is a pull request. If that is not enough, "
            "have an agent or a person try it."
        )
        inbox.raise_event(store, f"untested-{lane}-{head[:10]}", event)
    return f"Accepted for {head[:10]}: {verdict_text(data)}"


def verdict_text(checked: dict) -> str:
    """The result of a check in one line. The report has the whole sentences."""
    failed, untested = ("; ".join(shorten(entry, 160, placeholder=" ...") for entry in checked[key]) for key in ("failed", "untested"))
    parts = [f"{count(len(checked['failed']), 'fault')} ({failed})"] if failed else []
    parts += [f"not tested: {untested}"] if untested else []
    return ", ".join(parts) or "every criterion passes"


def _run(app: App, mine: Held, command: str) -> jobs.Result:
    """Run the tester's own tests. They are few, so they do not wait in line for the builds of other lanes."""
    lane, store = mine.lane, app.store
    with jobs.ticket(app.cfg, store, lane, app.session, "the tester's tests"):
        env, folder = jobs.lane_env(app.cfg, store, lane), app.repo.worktree(lane)
        result = jobs.run(app.cfg, command, folder, f"{lane}-qa", MINUTES, env, lambda: lanes.holds(store, mine))
    lanes.confirm(store, mine)
    return result


def _not_committed(repo: Repo, lane: str) -> list[str]:
    dirty = repo.dirty(repo.worktree(lane))
    return (
        [f"files that are not committed: {', '.join(line[3:] for line in dirty[:5])}. Commit your tests, remove the rest"] if dirty else []
    )


def _by_hand(command: str) -> bool:
    return NONE.match(command) is not None


def _first_line(criterion: str) -> str:
    return criterion.partition("\n")[0][:100]


def _refuse(found: list[str]) -> None:
    if found:
        raise LaneError("Not accepted yet:\n" + "\n".join(f"- {entry}" for entry in found))


# ---- what the lane still needs -----------------------------------------------------------------------------------------


def waits(store: Store, lane: str, head: str) -> str:
    """What to say while a tester is at work, or ""."""
    asked = last(store, ASKED, lane)
    if not asked or asked["ok"] or (asked["mode"] != "design" and asked["head"] != head):
        return ""
    again = f"lane qa {asked['mode']}" + ' "<why>"' * (asked["mode"] == "amend")
    return (
        f"a tester was asked to {JOBS[asked['mode']]}, and its report is not accepted yet. Until it answers, change nothing in the "
        f"worktree. If it is gone, `{again}` prints the text for a new one. If it says that it cannot finish, settle why first."
    )


def problem(cfg: Config, store: Store, repo: Repo, lane: str, head: str) -> str:
    """Why this commit cannot be queued yet because of the tester, or ""."""
    if not wanted(cfg, lane):
        return ""
    tests, checked = last(store, TESTS, lane), last(store, CHECKED, lane)
    if not tests:
        return "the plan gives this lane a tester, and nobody has asked it for tests: run `lane qa design`"
    if names := altered(repo, tests, head):
        return _altered_text(tests, names)
    if not checked:
        return "the tester has not checked the finished work: run `lane qa verify`"
    if checked["criteria"] != plans.criteria(cfg, lane):
        return "the acceptance criteria are not the ones any more that the tester checked: run `lane qa verify` again"
    if checked.get("tests") != tests["id"]:
        return "a tester has changed the tests since the work was checked: run `lane qa verify` again"
    if not checked["ok"]:
        repair = "Repair that, run `lane gate`, then" if checked["head"] == head else "When that is repaired,"
        return f"the tester found {verdict_text(checked)}. {repair} run `lane qa verify`. Its report: {checked['report']}"
    if integrity.moved_since(repo, checked["head"], head):
        return f"it changed by more than {integrity.SLACK} lines since the tester checked it: run `lane qa verify` again"
    return ""
