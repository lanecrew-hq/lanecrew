"""From a finished branch to a queued pull request.

`problems` lists everything that is missing at once, so a session fixes it in one round instead of one refusal at a time.
"""

from __future__ import annotations

import hashlib
import json
import re
import time

from . import inbox, integrity, jobs, lanes, qa
from .config import Config
from .errors import LaneError
from .forge import Change
from .lanes import Held
from .plan import Lane, overlap
from .repo import Repo
from .store import Store
from .words import count

LABELS = ("Evidence:", "Noticed:", "Gate integrity:")  # what the worker guide asks for
BOUNCED = "queue-bounced"
TESTING = "queue-testing"
WAITS = "waits for approval"  # the reason of a lane that stopped for one; `approve` looks for it


def open_pull_request(
    cfg: Config, store: Store, repo: Repo, forge, mine: Held, title: str | None = None, body: str | None = None
) -> Change:
    """Push the lane's branch and open its pull request. An open one keeps its title and text unless new ones are given."""
    folder, branch, number = repo.worktree(mine.lane), cfg.branch(mine.lane), lanes.get(store, mine.lane)["pr"]
    head = repo.rev("HEAD", cwd=folder) if folder.exists() else ""
    change = forge.find(branch)
    before = forge.get(number) if number and not change else None
    if before and _merged(cfg, before) and has_all(repo, before.head, head):
        raise LaneError(f"Pull request #{number} is merged already, with your last commit. `lane queue` finishes the lane.")
    if not head or repo.is_ancestor(head, repo.main_ref):
        raise LaneError(f"{branch} has no commits of its own yet: commit your work first.")
    title = title or (change.title if change else "")
    body = change.body if body is None and change else body
    if not title or body is None:
        raise LaneError("A new pull request needs --title and --body-file.")
    if missing := missing_lines(cfg, body):
        raise LaneError(f"The description needs a line for each of these, with something after it: {', '.join(missing)}")
    if problem := _approval_problem(cfg, store, repo, mine.lane, head, repo.changed(repo.main_ref, head)):
        raise LaneError(f"Not pushed: {problem}")  # a workflow could run as soon as GitHub has it
    lanes.confirm(store, mine)
    repo.push_branch(branch)
    if not change:
        change = forge.create(branch, title, body)
        store.note(f"pull request #{change.number}: {title}", mine.lane)
    elif (title, body) != (change.title, change.body):
        forge.update(change.number, title, body)
    if change.number != number:
        store.run("UPDATE lanes SET pr = ?, landed = '' WHERE id = ?", change.number, mine.lane)
    return change


def _merged(cfg: Config, change: Change) -> bool:
    """Whether somebody merged it into the main branch. Into another one is no landing."""
    return change.state == "merged" and change.base == cfg.project.main


def has_all(repo: Repo, head: str, commit: str) -> bool:
    """Whether a pull request that ends with `head` contains everything up to `commit`."""
    return commit == head or repo.is_ancestor(commit, head)


def missing_lines(cfg: Config, body: str) -> list[str]:
    labels = cfg.pull_request.required_lines
    return [label for label in labels if not text_under(body, label, (*LABELS, *labels))]


def text_under(body: str, label: str, labels: tuple[str, ...] = LABELS) -> str:
    """What the description says under a label: "Label: text", or a heading or label with text below it.

    `labels` are the ones that end it. Another "word:" at the start of a line belongs to the text.
    """
    lines = body.splitlines()
    for index, line in enumerate(lines):
        first = _after(label, line)
        if first is None:
            continue
        text = [first]
        for below in lines[index + 1 :]:
            if re.match(r"\s*#", below) or any(_after(other, below) is not None for other in labels):
                break
            text.append(below.rstrip())
        if found := "\n".join(text).strip():
            return found
    return ""


def _after(label: str, line: str) -> str | None:
    """The rest of a line that begins with this label, or None. "## Label" and "- **Label:** text" count too."""
    name = re.escape(label.rstrip(": "))
    found = re.match(rf"\s*(#+\s*)?[>*_\s-]*{name}\b[*_ ]*(:?)[*_ ]*(.*)", line, re.IGNORECASE)
    return found.group(3).strip() if found and (found.group(1) or found.group(2)) else None


# ---- before the queue --------------------------------------------------------------------------------------------------


def problems(cfg: Config, store: Store, repo: Repo, change: Change, mine: Held) -> list[str]:
    """Why this pull request cannot be queued yet. Each entry says what to do."""
    folder, main = repo.worktree(mine.lane), cfg.project.main
    head = repo.rev("HEAD", cwd=folder)
    found = []
    if dirty := repo.dirty(folder):
        found.append(f"{count(len(dirty), 'file')} not committed: {', '.join(line[3:] for line in dirty[:5])}")
    if change.head != head:
        found.append("the pull request does not have your last commit: run `lane pr` again")
    if change.draft:
        found.append(f"pull request #{change.number} is a draft: mark it ready")
    if change.base != main:
        found.append(f"pull request #{change.number} goes to {change.base}, not {main}")
    if missing := missing_lines(cfg, change.body):
        found.append(f"the description has no text for: {', '.join(missing)}")
    if cfg.gate.command:
        receipt = jobs.latest_receipt(store, "gate", head)
        if not receipt:
            found.append("the gate has not run on your last commit: run `lane gate`")
        elif not receipt["ok"]:
            found.append(f"the gate failed on your last commit: {json.loads(receipt['data'])['log']}")
    tree, conflicts = repo.merge_tree(repo.main_ref, head)
    if not tree:
        names = ", ".join(conflicts[:8])
        found.append(f"it conflicts with {main} in {names}: merge {main} into your branch, then run the gate again")
    diff, statuses = repo.diff(repo.main_ref, head), repo.changed(repo.main_ref, head)
    found.append(_review_problem(cfg, store, repo, mine.lane, head, diff, statuses))
    found.append(qa.problem(cfg, store, repo, mine.lane, head))
    weak = integrity.weakened(diff, statuses)
    if weak and not text_under(change.body, "Gate integrity:"):
        listed = "\n    ".join(weak[:15])
        found.append(
            f'these may weaken the checks. Undo them, or explain each in a "Gate integrity:" line of the description:\n    {listed}'
        )
    found.append(_approval_problem(cfg, store, repo, mine.lane, head, statuses))
    return [problem for problem in found if problem]


def _review_problem(cfg: Config, store: Store, repo: Repo, lane: str, head: str, diff: str, statuses: dict[str, str]) -> str:
    """Somebody else has to read a large change, and every change to a risky file."""
    limit, ignore = cfg.pull_request.review_above_lines, cfg.pull_request.review_ignore
    size = sum(integrity.own_lines(diff, ignore).values())
    risky = sorted(path for path in statuses if integrity.matches(path, cfg.pull_request.review_always))
    if not risky and (not limit or size <= limit):
        return ""
    heads = [row["head"] for row, _ in jobs.lane_receipts(store, "review", lane) if repo.rev(row["head"])]
    if since := [_since_review(repo, then, head, risky, ignore) for then in heads]:
        return since[0] if all(since) else ""  # one review that still holds is enough
    always = f"it changes files that always need a fresh review ({', '.join(risky[:8])})"
    why = always if risky else f"it changes {size} lines, and more than {limit} need a fresh review"
    return f"{why}: have an agent that did not write it read the diff, settle its findings, then run `lane reviewed`"


def _since_review(repo: Repo, then: str, head: str, risky: list[str], ignore: list[str]) -> str:
    """Why a review of the commit `then` does not cover `head`, or ""."""
    before, now = repo.blobs(then, risky), repo.blobs(head, risky)
    if changed := [path for path in risky if before.get(path) != now.get(path)]:
        return (
            f"{', '.join(changed[:8])} changed after the review, and in such a file every change needs one: have the new version "
            "reviewed, then run `lane reviewed`"
        )
    if integrity.moved_since(repo, then, head, ignore):
        return f"it changed by more than {integrity.SLACK} lines since its review: have the new version reviewed, then run `lane reviewed`"
    return ""


def _approval_problem(cfg: Config, store: Store, repo: Repo, lane: str, head: str, statuses: dict[str, str]) -> str:
    """Changes to the gate itself need the orchestrator's word, given for exactly those file contents."""
    files = sorted(path for path in statuses if integrity.matches(path, cfg.gate.protected))
    if not files:
        return ""
    contents = _fingerprint(repo, head, files)
    if store.one("SELECT 1 FROM receipts WHERE kind = 'approval' AND tree = ?", contents):
        return ""
    listed = ", ".join(files)
    text = f'{lane} changes files that decide what the gate checks: {listed}. Read them, then: lane approve {lane} "<why>"'
    inbox.raise_event(store, f"approve-{lane}-{contents[:10]}", text, urgent=True)
    return (
        f"it changes protected files ({listed}), and the orchestrator was asked to approve that. If nothing else is left to do, "
        f'run `lane pause "{WAITS}"`: the lane goes on as soon as it is approved'
    )


def _fingerprint(repo: Repo, head: str, files: list[str]) -> str:
    listed = repo.git("ls-tree", "-r", head, "--", *files)
    return hashlib.sha1("\n".join([*files, listed]).encode()).hexdigest()


def approve(cfg: Config, store: Store, repo: Repo, lane: str, why: str) -> str:
    """Allow a lane's current changes to protected files."""
    lanes.get(store, lane)
    head = repo.rev(f"refs/heads/{cfg.branch(lane)}")
    if not head:
        raise LaneError(f"{lane} has no branch yet.")
    files = sorted(path for path in repo.changed(repo.main_ref, head) if integrity.matches(path, cfg.gate.protected))
    if not files:
        raise LaneError(f"{lane} changes no protected files.")
    contents = _fingerprint(repo, head, files)
    text = f"Your changes to {', '.join(files)} are approved ({why}). Run `lane pr` again."
    with store.tx():
        row = lanes.get(store, lane)
        jobs.keep_receipt(store, "approval", head, contents, True, {"lane": lane, "why": why})
        if (row["state"], row["reason"]) == (lanes.PAUSED, WAITS):
            lanes.resume(store, lane, text)
            inbox.close(store, f"paused-{row['run']}")
        else:
            inbox.tell(store, lane, text)
        closed = inbox.close(store, f"approve-{lane}-{contents[:10]}")
    return f"Approved for {lane}: {', '.join(files)}.{closed}"


def record_review(store: Store, repo: Repo, mine: Held, commit: str, by: str, findings: int, fixed: int, notes: str) -> str:
    """Keep a receipt that someone other than the author read this commit. What came after it is not covered."""
    if fixed < findings and not notes:
        raise LaneError("Some findings were not fixed: say why with --notes.")
    head = repo.rev(commit, cwd=repo.worktree(mine.lane))
    if not head:
        raise LaneError(f"There is no commit {commit} here. Which one did {by} read?")
    data = {"lane": mine.lane, "by": by, "findings": findings, "fixed": fixed, "notes": notes}
    jobs.keep_receipt(store, "review", head, repo.tree(head), True, data)
    store.note(f"reviewed by {by}: {count(findings, 'finding')}, {fixed} fixed", mine.lane)
    return head


# ---- into the queue ----------------------------------------------------------------------------------------------------


def enter(store: Store, number: int, head: str) -> None:
    """Write down which commit was queued. One that is added later was not tested or read, so the queue does not land it."""
    store.run("INSERT OR REPLACE INTO queued (number, head, since) VALUES (?, ?, ?)", number, head, store.now())


def queue(cfg: Config, store: Store, repo: Repo, forge, mine: Held) -> Change:
    """Hand the lane's pull request to the queue. This ends the session's hold on the lane."""
    number, head = lanes.get(store, mine.lane)["pr"], repo.rev("HEAD", cwd=repo.worktree(mine.lane))
    change = forge.get(number) if number else None
    if change and _merged(cfg, change):
        return _finish(store, repo, change, mine, head)
    if not change or change.state != "open":
        raise LaneError("There is no open pull request for this lane yet: run `lane pr` first.")
    for _ in range(3):
        if change.head == head:
            break
        time.sleep(2)  # GitHub needs a moment after a push
        change = forge.get(number)
    repo.fetch()
    if found := problems(cfg, store, repo, change, mine):
        raise LaneError("Not queued yet:\n" + "\n".join(f"- {problem}" for problem in found))
    if change.has(BOUNCED):
        forge.label(number, remove=(BOUNCED,))
    with store.tx():
        lanes.confirm(store, mine)
        enter(store, number, head)  # before the label, because the conductor may look as soon as that is there
    forge.label(number, add=(cfg.queue.label,))
    try:
        _let_go(store, repo, change, mine, head)
    except LaneError:  # somebody else got the lane in this very moment, and may not want this
        store.run("DELETE FROM queued WHERE number = ? AND head = ?", number, head)
        forge.label(number, remove=(cfg.queue.label,))
        raise
    return change


def _let_go(store: Store, repo: Repo, change: Change, mine: Held, head: str) -> None:
    tree = repo.tree(head)
    with store.tx():
        jobs.keep_receipt(store, "queued", head, tree, True, {"lane": mine.lane})
        store.run("UPDATE lanes SET noticed = ? WHERE id = ?", text_under(change.body, "Noticed:"), mine.lane)
        lanes.end(store, mine, lanes.QUEUED, f"pull request #{change.number}")


def _finish(store: Store, repo: Repo, change: Change, mine: Held, head: str) -> Change:
    """Somebody merged the pull request before the lane was queued. If nothing is left over, the lane is done."""
    repo.fetch_change(change.number, change.head)
    if repo.dirty(repo.worktree(mine.lane)) or not has_all(repo, change.head, head):
        raise LaneError(
            f"Pull request #{change.number} is merged already, but without all of your work. Commit the rest and open another "
            "one with `lane pr`, or throw the rest away if it is not needed."
        )
    _let_go(store, repo, change, mine, head)
    lanes.landed(store, mine.lane, change.landed or head, f"pull request #{change.number}, merged by hand")
    return change


def outside_its_files(repo: Repo, lane: Lane, head: str) -> list[str]:
    """Files the change touches that the plan did not give to this lane."""
    if not lane.owns:
        return []
    return [path for path in repo.changed(repo.main_ref, head) if not any(overlap(entry, path) for entry in lane.owns)]
