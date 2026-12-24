"""The merge queue: test exactly the commit that lands.

Two pull requests can each be green and break the main branch together. So the queue merges up to `max_batch` of them on
top of main, tests that commit, and fast-forwards main to it only when it is green. A red batch is split until the pull
request at fault is alone; that one goes back to its lane, and the others land.

One `step` never waits for CI: it does one thing that can be done now and returns. The batch is written down before
anything is pushed, so a step that dies half way is finished by the next one.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass

from . import inbox, lanes
from .config import Config
from .errors import FAILED, LaneError
from .forge import Change, Verdict
from .pulls import BOUNCED, TESTING, enter, has_all
from .repo import Repo
from .store import Store
from .words import span

LOST_LIMIT = 3  # how often in a row the checks of a pull request, or of main, may be cancelled before that counts as red
REFUSED_LIMIT = 3  # how often main may refuse a green commit before the queue pauses: a network can fail for a moment
MISSING_SECONDS = 600  # how long a check may take to appear
SETTLE_SECONDS = 60  # when no checks are named: how long another workflow may take to start
FOLLOW_UP_SECONDS = 120  # how often to look for pull requests that someone merged, closed or took out by hand
SWEEPS = 5  # how often to try again to remove a branch of a test that is over: a remote can also forbid it
GONE_LIMIT = 20  # how many former ends of main to remember, from which somebody took it back
SKIP_MARKERS = re.compile(r"\[(skip ci|ci skip|no ci|skip actions|actions skip)\]", re.IGNORECASE)


@dataclass
class Batch:
    """Pull requests that are tested and landed together."""

    id: int
    branch: str
    mode: str  # [queue] mode when it was built: it says where its pull requests are and who tests it
    base: str  # the main branch's commit it was built on
    head: str  # the commit under test, and the one that lands
    members: list[dict]  # {"n": number, "head": commit, "told": whether its landing was announced}
    created: float
    failure: dict | None  # what its test said, while main is tested by itself: {"state", "detail", "why"}
    probe: str  # a commit with only the main branch in it, tested when a pull request has failed alone
    probed: float

    @property
    def numbers(self) -> str:
        return " ".join(f"#{member['n']}" for member in self.members)

    @property
    def probe_branch(self) -> str:
        return f"{self.branch}-main"


class MergeQueue:
    def __init__(self, cfg: Config, store: Store, repo: Repo, forge):
        self.cfg = cfg
        self.store = store
        self.repo = repo
        self.forge = forge
        self.main = cfg.project.main
        self.label = cfg.queue.label
        self.mode = cfg.queue.mode
        self.on_github = self.mode == "github"  # CI tests a pushed branch; otherwise this machine tests the commit

    def step(self) -> bool:
        """Do one thing that can be done now. True when there may be more to do at once."""
        if paused := self.store.get("queue_paused"):
            self.remind(paused)
        self.repo.fetch()
        self.watch_main()
        batch = self.current()
        if batch and batch.mode != self.mode:
            self.leave_mode(batch)
            batch = None
        due = self.store.now() - self.store.get("queue_follow_up", 0) >= FOLLOW_UP_SECONDS
        if self.mode == "manual" and not due:
            return False
        found = self.waiting()
        if due:
            self.follow_up(batch, found)
            self.store.set("queue_follow_up", self.store.now())  # not before: a failure must show again at the next step
        if paused or self.mode == "manual":
            return False
        return self.progress(batch, found) if batch else self.start(found)

    def watch_main(self) -> None:
        """Notice when somebody takes commits off the main branch. Lanes that began on them would bring them back."""
        now, (ref, before) = self.repo.rev(self.repo.main_ref), self.store.get("queue_main", ["", ""])
        if not now:
            raise LaneError(f"The main branch {self.main} was not found. Check [project] main in lanecrew.toml.")
        if (ref, before) == (self.repo.main_ref, now):
            return
        with self.store.tx():
            if ref == self.repo.main_ref and not self.repo.is_ancestor(before, now):
                self.store.set("queue_gone", [*self.store.get("queue_gone", []), before][-GONE_LIMIT:])
            self.store.set("queue_main", [self.repo.main_ref, now])

    # ---- the batch under test

    def current(self) -> Batch | None:
        columns = "id, branch, mode, base, head, members, created, failure, probe, probed"
        row = self.store.one(f"SELECT {columns} FROM batches WHERE state = 'testing' ORDER BY id DESC LIMIT 1")
        return Batch(**{**dict(row), "members": json.loads(row["members"]), "failure": json.loads(row["failure"])}) if row else None

    def progress(self, batch: Batch, found: dict[int, Change]) -> bool:
        """Move the batch on. True when it is over and the next one may start."""
        main = self.repo.rev(self.repo.main_ref)
        if self.repo.is_ancestor(batch.head, main):  # it landed; the step that landed it may not have told everyone
            self.finish(batch)
            return True
        if main != batch.base:
            return self.moved(batch, main)
        for member in batch.members:
            now = found.get(member["n"]) or self.forge.get(member["n"])
            if not self.has_label(now) or now.draft or now.base != self.main or now.head != member["head"]:
                return self.drop(batch, f"#{member['n']} changed or left the queue")
        if batch.failure:
            return self.failed(batch)

        verdict = self.result(batch.head, batch.branch, batch.created)
        if verdict.state in ("pending", "missing"):
            self.complain_if_slow(batch, batch.branch, verdict)
            return False
        if verdict.state == "green":
            if not self.still_wanted(batch):
                return False
            if words := self.repo.land(batch.head, batch.base):
                return self.refused(batch, words)
            self.finish(batch, f"green ({verdict.detail})")
            return True
        if verdict.state == "lost":
            return self.lost(batch, verdict.detail)
        if verdict.state == "blocked":
            return self.blocked(batch, verdict.detail)
        batch.failure = {
            "state": verdict.state,
            "detail": verdict.detail,
            "why": f"the checks failed on {self.main} plus this pull request: {verdict.detail}",
        }
        return self.failed(batch)

    def still_wanted(self, batch: Batch) -> bool:
        """Whether nobody has paused the queue, or taken one of these out of it, since this step began: GitHub may take its time."""
        queued = {row["number"]: row["head"] for row in self.store.all("SELECT number, head FROM queued")}
        return not self.store.get("queue_paused") and all(queued.get(member["n"]) == member["head"] for member in batch.members)

    def result(self, commit: str, branch: str, since: float) -> Verdict:
        """What the checks say about a commit, or pending. Checks that do not come are reported as such only after a while."""
        verdict, now = self.forge.checks(commit), self.store.now()
        if verdict.state == "missing" and self.on_github:
            self.repo.publish(commit, branch)  # does nothing, unless the step that built it died before its push
        if verdict.state in ("missing", "absent"):
            silent, key = self.store.get("queue_silent", {}), f"{verdict.state} {commit}"
            first = silent.setdefault(key, now)
            self.store.set("queue_silent", silent)
            late = now - first >= MISSING_SECONDS
            return verdict if late else Verdict("pending", verdict.detail)
        if verdict.state == "green" and self.on_github and not self.cfg.queue.checks and now - since < SETTLE_SECONDS:
            return Verdict("pending", "whether another workflow starts")
        return verdict

    def finish(self, batch: Batch, how: str = "") -> None:
        """Announce the landing. Each member is written down once it was told, so a restart goes on where this one died."""
        for member in batch.members:
            if member["told"]:
                continue
            number = member["n"]
            others = " ".join(f"#{other['n']}" for other in batch.members if other is not member)
            self.settle(number, member["head"], batch.head, f"pull request #{number}")
            self.leave(number)
            self.store.set("queue_landed", [*self.store.get("queue_landed", []), [number, self.store.now()]])
            self.say(number, f"Landed on {self.main} as {batch.head[:10]}." + (f" Tested together with {others}." if others else ""))
            member["told"] = True
            self.store.run("UPDATE batches SET members = ? WHERE id = ?", json.dumps(batch.members), batch.id)
        self.store.set("queue_good", batch.head)
        self.restart_clock()
        self.close(batch, "landed", how)

    def drop(self, batch: Batch, why: str) -> bool:
        """Stop testing this batch. Its pull requests stay queued, unless they were sent back, and join a later one."""
        for member in batch.members:
            self.forge.label(member["n"], remove=(TESTING,))
        self.close(batch, "dropped", why)
        return True

    def close(self, batch: Batch, state: str, why: str = "") -> None:
        self.store.run("UPDATE batches SET state = ?, detail = ? WHERE id = ?", state, why, batch.id)
        self.store.note(f"queue: {batch.numbers} {state}" + (f": {why}" if why else ""))
        self.store.set("queue_silent", None)
        self.store.set("queue_refused", None)
        self.store.set("queue_check", None)  # stops a local test that nobody needs any more
        self.remove_branch(batch, batch.branch)
        if batch.probe:
            self.remove_branch(batch, batch.probe_branch)

    def remove_branch(self, batch: Batch, branch: str) -> None:
        if batch.mode != "github" or self.repo.unpublish(branch):  # otherwise `sweep` tries again
            self.forget(branch)

    def sweep(self, batch: Batch | None) -> None:
        """Remove the branches that a step left behind because it died, or because the network failed."""
        used = (batch.branch, batch.probe_branch) if batch else ()
        tries, left = self.store.get("queue_left", {}), {}
        for branch in self.repo.git("for-each-ref", "--format=%(refname:lstrip=2)", "refs/lanecrew/").split():
            if branch in used:
                continue
            times = tries.get(branch, 0) + 1
            if self.repo.remote and not self.repo.unpublish(branch) and times < SWEEPS:
                left[branch] = times
            else:
                self.forget(branch)
        self.store.set("queue_left", left or None)

    # ---- whose fault it is

    def failed(self, batch: Batch) -> bool:
        """Find the pull request that is at fault, and send that one back. `batch.failure` says what went wrong."""
        result, numbers = f"red ({batch.failure['detail']})", [member["n"] for member in batch.members]
        if len(numbers) > 1:
            if not self.store.get("queue_next"):  # otherwise a person has said meanwhile what goes first
                self.store.set("queue_next", numbers[: (len(numbers) + 1) // 2])
            self.restart_clock()
            return self.drop(batch, f"{result}; half of it is tested next, to find the cause")
        if self.store.get("queue_good") != batch.base:
            # Written down, because its own checks are not looked at again: in local mode that could start them once more.
            self.store.run("UPDATE batches SET failure = ? WHERE id = ?", json.dumps(batch.failure), batch.id)
            alone = self.test_main(batch)
            if alone.state == "blocked":
                return self.blocked(batch, alone.detail)
            if alone.state == "pending":
                self.complain_if_slow(batch, batch.probe_branch, alone)
                return False
            if alone.state == "red" or alone.state == batch.failure["state"] == "absent":
                self.restart_clock()
                self.drop(batch, f"{result}, but {self.main} does not pass without it either")
                self.pause(
                    f"{self.main} does not pass its own checks ({alone.detail}), so nothing can land. If a queued pull request "
                    "repairs it, put that one first: lane mq first <number>"
                )
                return False
            # Green, or it cannot be tested: a workflow with a `paths` filter does not start for a commit without changes.
        self.bounce(numbers[0], batch.failure["why"])
        # One pass of main answers for one pull request. It has to pass again before the next one is blamed: CI may be broken.
        self.store.set("queue_good", None)
        self.restart_clock()
        return self.drop(batch, result)

    def test_main(self, batch: Batch) -> Verdict:
        """Test the main branch by itself. The commit is a new one without changes, so that the checks run afresh."""
        if not batch.probe:
            commit = self.repo.commit_tree(self.repo.tree(batch.base), [batch.base], f"Test {self.main} by itself")
            self.keep(commit, batch.probe_branch)
            self.store.run("UPDATE batches SET probe = ?, probed = ? WHERE id = ?", commit, self.store.now(), batch.id)
            self.store.note(f"queue: {batch.numbers} failed alone, so {self.main} is tested without it, to see whose fault it is")
            batch = self.current()
        verdict = self.result(batch.probe, batch.probe_branch, batch.probed)
        if verdict.state != "lost":
            return verdict
        if times := self.lost_too_often([f"{self.main} {batch.base[:10]}"], LOST_LIMIT):
            return Verdict("red", f"cancelled {times} times in a row, {verdict.detail}")
        self.remove_branch(batch, batch.probe_branch)
        self.store.set("queue_check", None)
        self.store.run("UPDATE batches SET probe = '' WHERE id = ?", batch.id)  # the next step makes another one
        return Verdict("pending", f"{self.main} by itself, again")

    def lost(self, batch: Batch, detail: str) -> bool:
        """Its checks were cancelled. That says nothing by itself, so it is tested again.

        But a job that runs into its time limit counts as cancelled too, and a test that hangs does so every time.
        """
        members = [f"#{member['n']} {member['head'][:10]}" for member in batch.members]
        times = self.lost_too_often(members, LOST_LIMIT if len(members) == 1 else 2)
        if not times:
            return self.drop(batch, f"its checks ended without a result ({detail})")
        batch.failure = {
            "state": "lost",
            "detail": f"cancelled {times} times in a row, {detail}",
            "why": f"its checks were cancelled {times} times in a row. Does something in it hang until the time limit? {detail}",
        }
        return self.failed(batch)

    def lost_too_often(self, tested: list[str], limit: int) -> int:
        """Count one more cancelled test for each of these. Returns how many one of them had in a row, once that reaches the limit."""
        lost = self.store.get("queue_lost", {})
        lost.update({name: lost.get(name, 0) + 1 for name in tested})
        self.store.set("queue_lost", lost)
        times = max(lost[name] for name in tested)
        return times if times >= limit else 0

    # ---- when it does not go by itself

    def blocked(self, batch: Batch, words: str) -> bool:
        """The tests were not even started. That is nobody's fault, and trying again does not help."""
        self.drop(batch, "its tests were not started")
        self.pause(f"GitHub did not start the tests ({words.rstrip('. ')})")
        return False

    def moved(self, batch: Batch, main: str) -> bool:
        last = self.last_result(batch)
        self.store.set("queue_result", {**last, "moves": last["moves"] + 1})
        return self.drop(batch, f"{self.main} moved to {main[:10]}, so it is tested again on top of that")

    def refused(self, batch: Batch, words: str) -> bool:
        """Main did not take a green batch, as far as the answer says. Look again before giving up."""
        self.repo.fetch()
        main = self.repo.rev(self.repo.main_ref)
        if self.repo.is_ancestor(batch.head, main):
            self.finish(batch, "green; it is there, although the push was reported as failed")
            return True
        if main != batch.base:
            return self.moved(batch, main)
        times = self.store.get("queue_refused", 0) + 1
        self.store.set("queue_refused", times)
        if times < REFUSED_LIMIT:
            raise LaneError(f"{self.main} did not take the tested commit, and the next step tries again: {words}", FAILED)
        self.store.set("queue_refused", None)
        self.pause(f"{self.main} does not accept the tested commit: {words}")
        return False

    def leave_mode(self, batch: Batch) -> None:
        """Somebody changed [queue] mode while this batch was tested."""
        why = f"[queue] mode is {self.mode} now"
        if "local" in (batch.mode, self.mode):  # its pull requests are in the other list, so their labels are out of reach
            self.close(batch, "dropped", why)
        else:
            self.drop(batch, why)

    def pause(self, why: str, by_hand: bool = False) -> None:
        """Stop until a person has looked. A batch that is still under test goes on after `resume`."""
        with self.store.tx():
            self.resume()
            self.store.set("queue_paused", why)
            self.store.set("queue_alarm", None if by_hand else True)
            self.remind(why)

    def resume(self) -> None:
        with self.store.tx():
            self.store.set("queue_paused", None)
            self.store.set("queue_alarm", None)
            inbox.forget(self.store, "queue-paused")

    def remind(self, why: str) -> None:
        """A pause that nobody ordered must not be forgotten, not even when the batch is closed and another one begins."""
        if self.store.get("queue_alarm"):
            text = f"The merge queue is paused: {why}. Fix that, then run: lane mq resume"
            inbox.raise_event(self.store, "queue-paused", text, urgent=True, every=inbox.HOUR)

    def last_result(self, batch: Batch) -> dict:
        """When a test last came to a result, and how often main moved since."""
        return self.store.get("queue_result") or {"at": batch.created, "moves": 0}

    def restart_clock(self) -> None:
        """A test came to a result, or the first pull request came in: how long the queue waits counts from here."""
        self.store.set("queue_result", {"at": self.store.now(), "moves": 0})
        self.store.set("queue_lost", None)
        inbox.forget(self.store, "queue-slow")

    def complain_if_slow(self, batch: Batch, branch: str, verdict: Verdict) -> None:
        last = self.last_result(batch)
        waited, moves = self.store.now() - last["at"], last["moves"]
        if verdict.state == "missing":
            text = (
                f"No check has started on {branch} ({batch.numbers}) for {span(self.store.now() - batch.created)}, and nothing lands "
                "until one does. Does a workflow run on pushes to queue/**? `lane doctor` looks for one. Or does a `paths` filter, or "
                "[skip ci] in a commit message, keep it from starting? `lane mq drop <number>` takes a pull request out."
            )
        elif waited >= self.cfg.queue.slow_after_minutes * 60:
            text = f"The merge queue has had no result for {span(waited)}. It tests {batch.numbers} on {branch}: {verdict.detail}."
            if moves:
                text += (
                    f" {self.main} moved {moves} times meanwhile, and each time the test begins again. Let those changes go "
                    "through the queue too, or have them wait."
                )
        else:
            return
        inbox.raise_event(self.store, "queue-slow", text, urgent=True, every=inbox.HOUR)

    # ---- the next batch

    def start(self, found: dict[int, Change]) -> bool:
        """Merge what is queued on top of main, in order, and have it tested. True when a batch was started."""
        base = self.repo.rev(self.repo.main_ref)
        head, members, candidates = base, [], self.candidates(found)
        if not candidates:
            self.store.set("queue_result", None)  # nothing waits, so nothing is slow
        elif not self.store.get("queue_result"):
            self.restart_clock()
        for change, queued_head in candidates:
            if len(members) == self.cfg.queue.max_batch:
                break
            if why := self.unfit(change, queued_head):
                self.bounce(change.number, why)
                continue
            if self.repo.is_ancestor(change.head, base):
                self.merged_by_hand(change)
                continue
            try:
                tree, conflicts = self.repo.merge_tree(head, change.head)
            except LaneError as error:
                raise LaneError(f"#{change.number} cannot be merged: {error}", error.code) from None
            if tree:
                title = SKIP_MARKERS.sub(r"(\1)", change.title)  # GitHub would not test a commit that is marked like that
                head = self.repo.commit_tree(tree, [head, change.head], f"Merge #{change.number}: {title}")
                members.append({"n": change.number, "head": change.head, "told": False})
            elif not members:
                self.bounce(change.number, f"it conflicts with {self.main} in {', '.join(conflicts[:8])}")
            # else: it conflicts with one ahead of it, and is tried again once that one has landed
        self.store.set("queue_next", None)
        if not members:
            return False
        branch = f"queue/{time.strftime('%Y%m%d-%H%M%S', time.gmtime(self.store.now()))}-{head[:8]}"
        self.keep(head, branch)
        sql = "INSERT INTO batches (branch, mode, base, head, members, state, created) VALUES (?, ?, ?, ?, ?, 'testing', ?)"
        self.store.run(sql, branch, self.mode, base, head, json.dumps(members), self.store.now())
        batch = self.current()
        self.store.note(f"queue: testing {batch.numbers} on {branch}")
        if self.on_github:
            self.repo.publish(head, branch)
        else:
            self.forge.checks(head)  # nobody else starts them
        for member in members:
            self.forge.label(member["n"], add=(TESTING,))
        return True

    def keep(self, commit: str, branch: str) -> None:
        """A name in this repository, so that Git does not clean the commit up, and `sweep` finds what is left of it."""
        self.repo.git("update-ref", f"refs/lanecrew/{branch}", commit)

    def forget(self, branch: str) -> None:
        self.repo.attempt("update-ref", "-d", f"refs/lanecrew/{branch}")

    def waiting(self) -> dict[int, Change]:
        """The queued pull requests.

        One that is new here got its label from a person, and is written down as it is now. So this looks at every step: a
        commit that comes after the label must not land unread. Nobody can say how soon the author of a fork adds one, so
        there a label is not enough, and no commit is written down.
        """
        found, now = {change.number: change for change in self.forge.queued()}, self.store.now()
        for change in found.values():
            sql = "INSERT OR IGNORE INTO queued (number, head, since) VALUES (?, ?, ?)"
            new = self.store.run(sql, change.number, "" if change.fork else change.head, now).rowcount
            if new and not change.fork:
                self.store.note(f"queue: #{change.number} got its label by hand, and is queued with {change.head[:10]}")
        for row in self.store.all("SELECT * FROM queued WHERE since < ?", now - FOLLOW_UP_SECONDS):
            # Asked for by itself, because GitHub may miss one for a moment, and then a later commit would count as the queued one.
            change = None if row["number"] in found else self.forge.get(row["number"])
            if change and not self.has_label(change):
                self.store.run("DELETE FROM queued WHERE number = ? AND since = ?", row["number"], row["since"])
        return found

    def has_label(self, change: Change | None) -> bool:
        return change is not None and change.state == "open" and change.has(self.label)

    def listed(self) -> list[Change]:
        """The queued pull requests for people, in the order in which they are tested. One whose label is new here comes last."""
        numbers = [row["number"] for row in self.store.all("SELECT number FROM queued ORDER BY since, number")]
        batch, first = self.current(), self.store.get("queue_next", [])
        now = [member["n"] for member in batch.members] if batch else []
        turns = {number: turn for turn, number in enumerate(sorted(numbers, key=lambda number: (number not in now, number not in first)))}
        return sorted(self.forge.queued(), key=lambda change: (turns.get(change.number, len(turns)), change.number))

    def candidates(self, found: dict[int, Change]) -> list[tuple[Change, str]]:
        """What is queued, and the commit that was queued: first come, first served.

        `queue_next` limits it to some of them: after a red batch to the half under suspicion, or to the one that has to go first.
        """
        first = self.store.get("queue_next", [])
        rows = [row for row in self.store.all("SELECT * FROM queued ORDER BY since, number") if row["number"] in found]
        chosen = [row for row in rows if row["number"] in first] or rows
        return [(found[row["number"]], row["head"]) for row in chosen]

    def unfit(self, change: Change, queued_head: str) -> str:
        """Why a queued pull request cannot be tested at all, or ""."""
        if change.draft:
            return "it is a draft"
        if change.base != self.main:
            return f"it goes to {change.base}, not {self.main}"
        if not change.head:
            return "its branch is gone"
        if not queued_head:
            return (
                "it comes from a fork, so its author can change it after somebody has read it, and a label does not say which "
                f"version was read. `lane mq add {change.number}` queues it as it is at that moment"
            )
        if change.head != queued_head:
            return f"{change.head[:10]} was added to it after it was queued, so nobody has tested or read that version"
        self.repo.fetch_change(change.number, change.head)
        if not self.repo.related(change.head, self.repo.main_ref):
            return f"it has no commit in common with {self.main}"
        for gone in self.store.get("queue_gone", []):
            if commit := self.repo.brings_back(change.head, gone)[:10]:
                return (
                    f"it contains {commit}, which somebody took off {self.main}, and would bring it back. Take that out of the "
                    f"branch: git rebase --onto {self.repo.main_name} {commit}. Or, if it has to come back: "
                    f"git rebase --no-ff {self.repo.main_name}"
                )
        return ""

    # ---- one pull request

    def add(self, number: int, commit: str = "") -> str:
        """Queue a pull request as it is now, also one without a lane. Returns its last commit, which has to be `commit` if given."""
        change = self.forge.get(number)
        if not change or change.state != "open":
            raise LaneError(f"There is no open pull request #{number}.")
        if not change.head.startswith(commit.lower()):
            raise LaneError(f"The last commit of #{number} is {change.head[:10]}, not {commit}. Read what was added to it.")
        enter(self.store, number, change.head)
        self.forge.label(number, add=(self.label,), remove=(BOUNCED,))
        return change.head

    def put_first(self, number: int) -> None:
        """Test this one next, and by itself: for example a pull request that repairs the main branch."""
        if number not in self.waiting():
            raise LaneError(f"#{number} is not queued. `lane mq add {number}` queues it.")
        self.store.set("queue_next", [number])

    def leave(self, number: int) -> None:
        """Take a pull request out of the queue and say nothing about it."""
        self.forge.label(number, remove=(self.label, TESTING))
        self.store.run("DELETE FROM queued WHERE number = ?", number)

    def bounce(self, number: int, why: str) -> None:
        """Take a pull request out of the queue and send its lane back to work. The lane goes first, in case GitHub fails."""
        row = self.store.one("SELECT * FROM lanes WHERE pr = ? AND state != ?", number, lanes.DONE)
        text = f"{lanes.SENT_BACK} #{number} back: {why}"
        if row and row["state"] == lanes.QUEUED:
            lanes.resume(self.store, row["id"], text)
        else:
            self.store.note(f"queue: #{number} sent back: {why}")
            if row and row["state"] in lanes.ACTIVE:
                inbox.tell(self.store, row["id"], text)
        self.forge.label(number, add=(BOUNCED,))
        self.leave(number)
        self.say(number, f"Sent back by the queue: {why}.\n\nWhen that is settled, queue it again.")

    def say(self, number: int, text: str) -> None:
        """Comment on a pull request. Comments are for people, so nothing stops when one cannot be written."""
        try:
            self.forge.comment(number, text)
        except LaneError as error:
            self.store.note(f"queue: no comment on #{number}: {error}")

    def settle(self, number: int, head: str, commit: str, how: str) -> None:
        """A pull request is on main, so its lane is done, unless a session works on it or it has more commits than that."""
        self.forge.landed(number, head)
        row = self.store.one("SELECT * FROM lanes WHERE pr = ? AND state != ?", number, lanes.DONE)
        if not row:
            return
        last = self.repo.rev(f"refs/heads/{self.cfg.branch(row['id'])}")
        finished = row["state"] not in lanes.ACTIVE and (not last or has_all(self.repo, head, last))
        if finished or row["state"] == lanes.QUEUED:
            lanes.landed(self.store, row["id"], commit, how)
        elif row["landed"] != commit:  # it is told once
            text = (
                f"Pull request #{number} is on {self.main} already, as {commit[:10]}. If the work is complete, `lane queue` finishes "
                "the lane. If not, go on: `lane pr` opens another pull request for the rest."
            )
            with self.store.tx():
                self.store.run("UPDATE lanes SET landed = ? WHERE id = ?", commit, row["id"])
                inbox.tell(self.store, row["id"], text)

    # ---- what people did by hand

    def follow_up(self, batch: Batch | None, found: dict[int, Change]) -> None:
        """Catch up with pull requests of lanes that someone merged, closed, reviewed or took out of the queue."""
        self.sweep(batch)
        self.close_leftovers()
        under_test = {member["n"] for member in batch.members} if batch else set()  # `progress` looks after these
        for row in self.store.all("SELECT * FROM lanes WHERE pr IS NOT NULL AND state != ?", lanes.DONE):
            lane, number = row["id"], row["pr"]
            if number in under_test:
                continue
            change = found.get(number) or self.forge.get(number)
            if change and change.state == "merged" and change.base == self.main:
                self.merged_by_hand(change)
            elif row["state"] != lanes.QUEUED:
                continue
            elif change and change.state == "merged":
                self.set_aside(lane, f"pull request #{number} was merged into {change.base}, not {self.main}")
            elif not change or change.state == "closed":
                self.set_aside(lane, f"pull request #{number} was closed without merging")
            elif self.mode == "manual":
                self.send_back_if_needed(change)
            elif not change.has(self.label):
                self.set_aside(lane, f"pull request #{number} was taken out of the queue")

    def merged_by_hand(self, change: Change) -> None:
        self.settle(change.number, change.head, change.landed or change.head, f"pull request #{change.number}, merged by hand")
        if change.has(self.label) or change.has(TESTING):
            self.leave(change.number)

    def send_back_if_needed(self, change: Change) -> None:
        """Manual mode: a person merges, so only a reviewer's or the checks' "no" sends the lane back to work."""
        if self.forge.changes_requested(change.number, change.head):
            self.bounce(change.number, "a reviewer asked for changes")
        elif (verdict := self.forge.checks(change.head)).state == "red":
            self.bounce(change.number, f"its checks failed: {verdict.detail}")

    def set_aside(self, lane: str, why: str) -> None:
        """Someone stepped in on purpose, so no session goes on with this lane until the orchestrator says how."""
        text = f'{lane} is paused: {why}. To go on with it: lane resume {lane} "<what to do>"'
        with self.store.tx():
            lanes.move(self.store, lane, lanes.PAUSED, why, why)
            inbox.raise_event(self.store, f"set-aside-{lane}-{int(self.store.now())}", text, urgent=True)

    def close_leftovers(self) -> None:
        """GitHub marks a landed pull request as merged by itself, except when it missed that, or a commit came too late."""
        waiting = []
        for number, at in self.store.get("queue_landed", []):
            if self.store.now() - at < FOLLOW_UP_SECONDS:
                waiting.append([number, at])
                continue
            change = self.forge.get(number)
            if not change or change.state != "open":
                continue
            if self.repo.is_ancestor(change.head, self.repo.main_ref):
                self.forge.close(number)
                continue
            text = (
                f"Pull request #{number} has landed, but {change.head[:10]} was added to it too late: that commit was not tested and is "
                f"not on {self.main}. Look at it: {change.url}. If it is needed, give it to a lane. Then close the pull request."
            )
            inbox.raise_event(self.store, f"too-late-{number}", text, urgent=True)
        self.store.set("queue_landed", waiting or None)
