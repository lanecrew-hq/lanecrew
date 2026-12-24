"""Where pull requests live and who tests them.

GitHubForge uses the `gh` command, so it needs no token of its own. LocalForge keeps a list of changes in the state file
and tests with the project's gate command on this machine; it serves repositories that are not on GitHub.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from urllib.parse import quote

from . import jobs
from .config import Config
from .errors import FAILED, LaneError
from .repo import NO_WINDOW, Repo, github_slug
from .store import Store

COLOURS = ("CLICOLOR_FORCE", "GH_FORCE_TTY")  # settings of a person that would put colours into the JSON
INSIDERS = ("OWNER", "MEMBER", "COLLABORATOR")  # on a public repository anybody can write a review


@dataclass(frozen=True)
class Change:
    """A pull request, on GitHub or in the local list."""

    number: int
    title: str
    body: str
    branch: str
    head: str
    base: str
    state: str  # open, merged or closed
    draft: bool = False
    labels: tuple[str, ...] = ()
    url: str = ""
    landed: str = ""  # the commit it became on the main branch, when a person merged it
    fork: bool = False  # its branch is in somebody else's repository

    def has(self, label: str) -> bool:
        """Whether it carries a label. GitHub keeps the capitals of whoever used the label first."""
        return label.lower() in (name.lower() for name in self.labels)


@dataclass(frozen=True)
class Verdict:
    """What the checks say about one commit.

    missing: nothing has started on it. pending: something still runs. green, red.
    lost:    cancelled, which says nothing about the change.
    absent:  everything is over, and a check that has to be there is not.
    blocked: GitHub did not start one of them, and says why.
    """

    state: str
    detail: str = ""


@dataclass(frozen=True)
class Check:
    """One result on a commit: green, red, pending, lost or skipped. `url` is where its log is, or else what it says."""

    name: str
    state: str
    url: str = ""


class GitHubForge:
    def __init__(self, cfg: Config, repo: Repo):
        self.cfg = cfg
        self.host, self.slug = github_slug(repo.remote_url)
        if not self.slug:
            raise LaneError(
                f'queue.mode is "{cfg.queue.mode}", but remote {cfg.project.remote} has no GitHub address. '
                'Set [queue] mode = "local" to land without GitHub.'
            )

    # ---- talking to GitHub

    def api(self, path: str, method: str = "GET", fields: dict | None = None, missing_ok: bool = False):
        """One call of the REST API below repos/<owner>/<name>/. Returns the decoded answer."""
        command = ["gh", "api", "--method", method, f"repos/{self.slug}/{path}".rstrip("/"), "--hostname", self.host]
        if fields is not None:
            command += ["--input", "-"]
        env = {name: value for name, value in os.environ.items() if name not in COLOURS}
        try:
            done = subprocess.run(
                command,
                env={**env, "NO_COLOR": "1", "GH_PROMPT_DISABLED": "1"},
                input=json.dumps(fields) if fields is not None else "",
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                creationflags=NO_WINDOW,
            )
        except FileNotFoundError:
            raise LaneError("The GitHub command line tool `gh` is not installed: https://cli.github.com") from None
        except subprocess.TimeoutExpired:
            raise LaneError(f"GitHub did not answer within a minute ({method} {path}).", FAILED) from None
        if done.returncode:
            words = " ".join(done.stderr.split())[:300]
            if missing_ok and ("HTTP 404" in words or "No commit found" in words):
                return None
            if "HTTP 307" in words:
                words += ". Was the repository renamed? Then give Git its new address: git remote set-url"
            raise LaneError(f"GitHub refused {method} {path}: {words}", FAILED)
        return json.loads(done.stdout) if done.stdout.strip() else None

    def pages(self, path: str, key: str = "", missing_ok: bool = False) -> list:
        """Every row of a listing, 100 at a time."""
        rows, page = [], 1
        while True:
            answer = self.api(f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}", missing_ok=missing_ok)
            if answer is None:
                return rows
            found = answer[key] if key else answer
            rows += found
            if len(found) < 100:
                return rows
            page += 1

    # ---- pull requests

    def get(self, number: int) -> Change | None:
        data = self.api(f"pulls/{number}", missing_ok=True)
        return self._change(data) if data else None

    def find(self, branch: str) -> Change | None:
        """The open pull request of a branch."""
        owner = self.slug.split("/")[0]
        found = self.api(f"pulls?state=open&head={quote(f'{owner}:{branch}')}")
        return self._change(found[0]) if found else None

    def create(self, branch: str, title: str, body: str) -> Change:
        fields = {"title": title, "body": body, "head": branch, "base": self.cfg.project.main}
        return self._change(self.api("pulls", "POST", fields))

    def update(self, number: int, title: str, body: str) -> None:
        self.api(f"pulls/{number}", "PATCH", {"title": title, "body": body})

    def queued(self) -> list[Change]:
        """Open pull requests that carry the queue label. GitHub's listing lags, so each one is read again."""
        label = self.cfg.queue.label
        rows = self.pages(f"issues?state=open&labels={quote(label)}")
        changes = [self.get(row["number"]) for row in rows if "pull_request" in row]
        return [change for change in changes if change and change.state == "open" and change.has(label)]

    def label(self, number: int, add: tuple[str, ...] = (), remove: tuple[str, ...] = ()) -> None:
        if add:
            self.api(f"issues/{number}/labels", "POST", {"labels": list(add)})
        for name in remove:
            self.api(f"issues/{number}/labels/{quote(name, safe='')}", "DELETE", missing_ok=True)

    def comment(self, number: int, text: str) -> None:
        self.api(f"issues/{number}/comments", "POST", {"body": text})

    def landed(self, number: int, head: str) -> None:
        """GitHub marks a pull request merged by itself once its head is on the main branch."""

    def close(self, number: int) -> None:
        self.api(f"pulls/{number}", "PATCH", {"state": "closed"})

    def changes_requested(self, number: int, head: str) -> bool:
        """Whether the latest word on this very commit from someone who works on the repository is "changes requested"."""
        latest = {}
        for review in self.pages(f"pulls/{number}/reviews"):
            if review["author_association"] not in INSIDERS or review["commit_id"] != head:
                continue
            if review["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                latest[(review.get("user") or {}).get("login")] = review["state"]
        return "CHANGES_REQUESTED" in latest.values()

    def _change(self, data: dict) -> Change:
        return Change(
            number=data["number"],
            title=data["title"],
            body=data.get("body") or "",
            branch=data["head"]["ref"],
            head=data["head"]["sha"],
            base=data["base"]["ref"],
            state="merged" if data.get("merged_at") else data["state"],
            draft=bool(data.get("draft")),
            labels=tuple(label["name"] for label in data.get("labels", [])),
            url=data["html_url"],
            landed=(data.get("merge_commit_sha") or "") if data.get("merged_at") else "",
            fork=_repository(data["head"]) != _repository(data["base"]),
        )

    # ---- checks

    def checks(self, commit: str) -> Verdict:
        """The verdict of the named checks, or of every GitHub Actions run on the commit when none are named."""
        verdict = self._verdict(commit)
        return self._verdict(commit, closer=True) if verdict.state == "red" else verdict

    def _verdict(self, commit: str, closer: bool = False) -> Verdict:
        wanted = self.cfg.queue.checks
        if not wanted:
            jobs = _worst(self._jobs(commit, closer)) if closer else None
            if jobs and jobs.state == "blocked":
                return jobs
            runs = self._workflow_runs(commit)
            return _worst(runs) or (Verdict("absent", "every workflow was skipped") if runs else NOTHING)
        reported = [*self._jobs(commit, closer), *self._statuses(commit)]
        named = [check for check in reported if check.name in wanted]
        done = {check.name for check in named} - {check.name for check in named if check.state == "skipped"}
        verdict, open_ones = _worst(named), [name for name in wanted if name not in done]
        if not open_ones or (verdict and verdict.state in ("red", "blocked")):
            return verdict
        return self._without(open_ones[0], verdict, reported, self._workflow_runs(commit))

    def _without(self, name: str, verdict: Verdict | None, reported: list[Check], runs: list[Check]) -> Verdict:
        """A named check has no result: it was skipped, or is not there. Does one still come, and if not, why?"""
        everything, skipped = [*reported, *runs], any(check.name == name for check in reported)
        if not everything:
            return NOTHING
        if any(check.state == "pending" for check in everything):
            return Verdict("pending", f"{name} has not reported yet")
        if verdict and verdict.state == "lost":
            return verdict
        bad = [[check for check in checks if check.state in ("red", "blocked", "lost")] for checks in (reported, runs)]
        cause = _worst(bad[0]) or _worst(bad[1])  # a job says more than the workflow that it belongs to
        if cause and skipped:  # GitHub skips a job when one that it needs has failed
            return Verdict(cause.state, f"{name} was skipped after {cause.detail}")
        return Verdict("absent", f"{name} was skipped" if skipped else f"{name} did not run")

    def _workflow_runs(self, commit: str) -> list[Check]:
        """The runs of GitHub Actions on a commit. A run that was started again replaces the one before, but not that of another branch."""
        found = {}
        for run in sorted(self.pages(f"actions/runs?head_sha={commit}", "workflow_runs"), key=lambda run: run["id"]):
            check, same = Check(run["path"], _state(run), run["html_url"]), (run["path"], run["event"], run["head_branch"])
            if check.state != "skipped" or same not in found:
                found[same] = check
        return list(found.values())

    def _jobs(self, commit: str, closer: bool) -> list[Check]:
        """The jobs of GitHub Actions on a commit, and what other apps report. Two workflows can use the same name.

        A job that GitHub did not even start looks like one that failed. `closer` tells them apart, with one more question for each.
        """
        found = []
        for run in self.pages(f"commits/{commit}/check-runs", "check_runs", missing_ok=True):
            refusal = self._refusal(run) if closer and _state(run) == "red" else ""
            found.append(Check(run["name"], "blocked", refusal) if refusal else Check(run["name"], _state(run), run["html_url"]))
        return found

    def _refusal(self, run: dict) -> str:
        """GitHub's words when it did not start this job, for example because the account's budget is used up."""
        notes = self.api(f"check-runs/{run['id']}/annotations") if run["output"]["annotations_count"] else []
        return next((note["message"] for note in notes if note["message"].startswith("The job was not started")), "")

    def _statuses(self, commit: str) -> list[Check]:
        """What CI systems outside of GitHub Actions report."""
        found, answer = [], self.api(f"commits/{commit}/status?per_page=100", missing_ok=True)
        for status in answer["statuses"] if answer else ():
            state = {"success": "green", "pending": "pending"}.get(status["state"], "red")
            found.append(Check(status["context"], state, status["target_url"] or status.get("description") or ""))
        return found


NOTHING = Verdict("missing", "no check has started on it")


def _repository(side: dict) -> str:
    """The repository that one side of a pull request is in, or "" when it was deleted."""
    return (side["repo"] or {}).get("full_name", "")


def _state(run: dict) -> str:
    if run["status"] != "completed":
        return "pending"
    if run["conclusion"] in ("success", "neutral"):
        return "green"
    if run["conclusion"] == "skipped":
        return "skipped"
    return "lost" if run["conclusion"] in ("cancelled", "stale") else "red"


def _worst(found: list[Check]) -> Verdict | None:
    """What several checks add up to. A red one settles it, whatever else still runs. None when all of them were skipped."""
    for state in ("red", "blocked", "pending", "lost"):
        for check in found:
            if check.state == state:
                return Verdict(state, f"{check.name}: {check.url}" if check.url else check.name)
    green = [check.name for check in found if check.state == "green"]
    return Verdict("green", ", ".join(dict.fromkeys(green))) if green else None


class LocalForge:
    """Changes in the state file, tested by the gate command in a worktree of their own."""

    def __init__(self, cfg: Config, repo: Repo, store: Store):
        self.cfg = cfg
        self.repo = repo
        self.store = store

    def get(self, number: int) -> Change | None:
        row = self.store.one("SELECT * FROM changes WHERE number = ?", number)
        return self._change(row) if row else None

    def find(self, branch: str) -> Change | None:
        row = self.store.one("SELECT * FROM changes WHERE branch = ? AND state = 'open' ORDER BY number DESC", branch)
        change = self._change(row) if row else None
        return change if change and change.state == "open" else None

    def create(self, branch: str, title: str, body: str) -> Change:
        with self.store.tx():
            sql = "INSERT INTO changes (branch, title, body, state) VALUES (?, ?, ?, 'open')"
            number = self.store.run(sql, branch, title, body).lastrowid
        return self.get(number)

    def update(self, number: int, title: str, body: str) -> None:
        self.store.run("UPDATE changes SET title = ?, body = ? WHERE number = ?", title, body, number)

    def queued(self) -> list[Change]:
        changes = [self._change(row) for row in self.store.all("SELECT * FROM changes WHERE state = 'open' ORDER BY number")]
        return [change for change in changes if change.state == "open" and change.has(self.cfg.queue.label)]

    def label(self, number: int, add: tuple[str, ...] = (), remove: tuple[str, ...] = ()) -> None:
        with self.store.tx():
            row = self.store.one("SELECT labels FROM changes WHERE number = ?", number)
            if not row and not add:
                return  # it is on GitHub, from a time when the project landed there
            if not row:
                raise LaneError(f"There is no pull request #{number}.")
            labels = [name for name in json.loads(row["labels"]) if name not in remove and name not in add] + list(add)
            self.store.run("UPDATE changes SET labels = ? WHERE number = ?", json.dumps(labels), number)

    def comment(self, number: int, text: str) -> None:
        """Nobody reads comments here: the history of the lane says the same."""

    def landed(self, number: int, head: str) -> None:
        self.store.run("UPDATE changes SET state = 'merged', head = ? WHERE number = ?", head, number)

    def close(self, number: int) -> None:
        self.store.run("UPDATE changes SET state = 'closed' WHERE number = ?", number)

    def changes_requested(self, number: int, head: str) -> bool:
        return False

    def checks(self, commit: str) -> Verdict:
        """Start the gate command on the commit if nobody has, and report on it.

        That the gate passed in the lane's own worktree does not count: files that Git ignores may have helped there.
        """
        known = jobs.latest_receipt(self.store, "queue", commit)
        if known:
            data = json.loads(known["data"])
            return Verdict("green" if known["ok"] else "red", f"{data.get('what', 'the gate command')}, log {data['log']}")
        if self.store.get("queue_check", {}).get("commit") != commit:
            jobs.start_queue_check(self.cfg, self.store, commit)
        elif not jobs.queue_check_running(self.store, commit):
            log = self.cfg.path("logs", "queue-check-process.log").as_posix()
            return Verdict("lost", f"the gate command stopped without a result, see {log}")
        return Verdict("pending", "the gate command")

    def _change(self, row) -> Change:
        """As on GitHub: merged as soon as its last commit is on main, whoever put it there. Later commits don't belong to it."""
        head = row["head"] or self.repo.rev(f"refs/heads/{row['branch']}")
        merged = row["state"] == "merged" or (row["state"] == "open" and head and self.repo.is_ancestor(head, self.repo.main_ref))
        return Change(
            number=row["number"],
            title=row["title"],
            body=row["body"],
            branch=row["branch"],
            head=head,
            base=self.cfg.project.main,
            state="merged" if merged else row["state"],
            labels=tuple(json.loads(row["labels"])),
            landed=self.repo.arrival(head) if merged and head else "",
        )


def connect(cfg: Config, repo: Repo, store: Store):
    return LocalForge(cfg, repo, store) if cfg.queue.mode == "local" else GitHubForge(cfg, repo)
