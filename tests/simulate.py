"""Random histories of the merge queue, and the rules that must hold in every one of them.

    python tests/simulate.py 1 50        the histories 1 to 50
    python tests/simulate.py 17 1 -v     number 17 again, with everything that happens in it

The other tests cover cases that somebody thought of. Here sessions and strangers queue pull requests, people push, label,
close and merge at any moment, tests are slow, red or cancelled, the network fails, and the conductor dies between any two
operations. In the end nothing unusual happens any more, and then everything has to land, to go back, or to be told to
somebody. The same number always gives the same history.
"""

import os
import random
import re
import subprocess
import sys
import time
import traceback
import types
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from lanecrew import inbox, jobs, lanes, pulls
from lanecrew.errors import FAILED, LaneError
from lanecrew.forge import GitHubForge
from lanecrew.mergequeue import MergeQueue
from lanecrew.repo import Repo
from lanecrew.store import Store

from support import BODY, ProjectTest, git
from test_github import GitHub, run_of

LANES = ("A", "B", "C", "D", "E")
PERSON = ("-c", "user.name=Person", "-c", "user.email=person@example.invalid")


class Died(BaseException):
    """The conductor's process is gone."""


class Broken(Exception):
    """A rule does not hold."""


def expect(holds, text):
    if not holds:
        raise Broken(text)


def fails(*command, cwd):
    return subprocess.run(command, cwd=cwd, capture_output=True).returncode != 0


class World(ProjectTest):
    def __init__(self, number, verbose=False):
        super().__init__("happen")
        self.random, self.verbose = random.Random(number), verbose
        self.mode, self.remote = self.random.choice((("github", True), ("github", True), ("local", False), ("local", True)))
        self.named = self.mode == "github" and self.random.random() < 0.4
        self.settings = f"max_batch = {self.random.choice((1, 2, 3, 5))}\n" + ('checks = ["tests"]\n' if self.named else "")
        self.said, self.serial = [], 0
        self.calm = False  # whether the time of surprises is over
        self.fuse, self.fault = None, ""  # what goes wrong in this pass, and after how many operations
        self.excused = False  # whether this pass may fail
        self.refusals = 0  # pushes to main that failed, in a row
        self.offline = set()  # branches that could not be removed once already
        self.queued = {}  # number: the commits that somebody queued
        self.labelled = set()  # queued by a person's label, which the conductor has not seen yet
        self.added = set()  # queued with `lane mq add`, and not out of the queue since
        self.last_label = 0  # the pull request that got one last
        self.tested, self.running = {}, set()  # commit: what its test said, and the tests that run on this computer
        self.lost = Counter()
        self.by_hand = set()  # commits that a person put on main

    def happen(self):
        """One history, from the first pull request to the end."""
        self.clock.stopped = 1_800_000_000.0
        if self.mode == "github":
            self.github = GitHub(self.bare)
        self.home = self.bare if self.remote else self.root  # where the main branch is that counts
        self.forward(0)
        self.plan(*LANES, cap=5)
        self.boss, self.conductor = self.app("boss"), self.app()
        self.mains = [self.main()]
        self.install_faults()
        kinds = {
            self.conduct: 30,
            self.tests_end: 16,
            self.session_works: 9,
            self.stranger_opens: 4,
            self.person_labels: 3,
            self.commit_comes: 5,
            self.command: 4,
            self.orchestrator_resumes: 2,
            self.person_pushes: 2,
            self.person_repairs: 1,
            self.person_breaks: 0.7,
            self.person_takes_out: 1,
            self.person_closes: 1,
            self.person_merges: 1,
            self.person_drafts: 1,
            self.batch_closes: 0.4,
        }
        for _ in range(self.random.choice((40, 80, 140))):
            self.forward(self.random.choice((0.01, 0.1, 0.5, 1.1, 1.1, 3, 12)))
            self.random.choices(list(kinds), list(kinds.values()))[0]()
        self.calm = True
        self.note("---- from here on nothing unusual happens")
        self.come_to_an_end()

    def note(self, text):
        self.said.append(text)
        if self.verbose:
            print("   ", text, flush=True)

    def forward(self, minutes):
        """Move the clock, also for the dates in commits: so the same history has the same hashes."""
        self.clock.forward(minutes)
        os.environ["GIT_COMMITTER_DATE"] = os.environ["GIT_AUTHOR_DATE"] = f"{int(self.clock())} +0000"

    def app(self, session=""):
        app = super().app(session)
        if self.mode == "github":
            app.repo.remote_url = "https://github.com/o/r.git"
        return app

    def queue(self, app):
        return MergeQueue(app.cfg, app.store, app.repo, app.forge)

    # ---- what goes wrong

    def install_faults(self):
        """Put a chance to die or to fail around everything that the queue does to the outside, and watch what it decides."""
        world, chance = self, self.random.random
        land, real_push = Repo.land, Repo._push

        def burning(function, kind="any"):
            def call(*args, **words):
                world.burn(kind)
                answer = function(*args, **words)
                world.burn(kind)  # done, but the one who asked never hears of it
                return answer

            return call

        def push(repo, *words):
            branch, delete = words[-1].rpartition("refs/heads/")[2], words[0] == "--delete"
            if world.calm or branch == "main" or branch in world.offline or chance() > 0.06:
                return real_push(repo, *words)
            if delete:
                world.offline.add(branch)
            world.excused = True
            world.note(f"no network while {branch} is {'removed' if delete else 'pushed'}")
            return subprocess.CompletedProcess([], 128, "", "Could not resolve host")

        def land_or_not(repo, commit, base):
            luck = 0.5 if world.calm else chance()
            if luck < 0.05:
                world.person_pushes()
            elif luck < 0.10:
                world.commit_comes()
            elif luck < 0.22:
                world.note("the landing fails")
                world.refusals += 1
                return "Could not resolve host"
            words = land(repo, commit, base)
            world.refusals = world.refusals + 1 if words or luck > 0.95 else 0
            if luck > 0.95 and not words:
                world.note("the landing works, but is reported as failed")
            return words or ("the connection was reset" if luck > 0.95 else "")

        def start_check(cfg, store, commit):
            store.set("queue_check", {"commit": commit, "at": store.now()})
            world.running.add(commit)

        self.replace(Repo, "git", burning(Repo.git))
        self.replace(Repo, "_push", burning(push))
        self.replace(Repo, "land", land_or_not)
        self.replace(Store, "run", burning(Store.run))
        if self.mode == "github":
            self.replace(GitHubForge, "api", lambda forge, *words, **more: burning(world.github.api, "network")(*words, **more))
        else:
            self.replace(jobs, "start_queue_check", start_check)
            self.replace(jobs, "queue_check_running", lambda store, commit: commit in world.running)
        for name, check in {"bounce": self.check_bounce, "set_aside": self.check_set_aside, "pause": self.check_pause}.items():
            self.replace(MergeQueue, name, self.watched(getattr(MergeQueue, name), check))
        self.replace(MergeQueue, "lost", self.watched(MergeQueue.lost, self.count_lost))

    def replace(self, owner, name, function):
        self.addCleanup(setattr, owner, name, getattr(owner, name))
        setattr(owner, name, function)

    def watched(self, function, before):
        def call(queue, *args, **words):
            before(queue, *args, **words)
            return function(queue, *args, **words)

        return call

    def burn(self, kind):
        if self.fuse is None:
            return
        self.fuse -= 1
        if self.fuse > 0 or self.fault not in ("death", kind):
            return
        self.fuse, self.excused = None, True
        if self.fault == "death":
            raise Died
        raise LaneError("GitHub did not answer", FAILED)

    # ---- the rules

    def is_green(self, commit):
        """Whether the project's check passes on a commit: the truth, however the tests end."""
        numbers = git("grep", "-h", "", commit, "--", "facts", cwd=self.root).split()
        return sum(map(int, numbers)) <= 10

    def check_bounce(self, queue, number, why):
        self.note(f"-> #{number} is sent back: {why[:100]}")
        change, batch = self.boss.forge.get(number), queue.current()
        if why.startswith("the checks failed on"):
            expect([member["n"] for member in batch.members] == [number], f"#{number} is blamed for a batch of several")
            expect(not self.is_green(batch.head), f"#{number} is blamed for a green test")
            expect(self.is_green(batch.base), f"#{number} is blamed for a broken main branch")
        elif why.startswith("its checks were cancelled"):
            expect(self.lost[number, batch.members[0]["head"]] >= 3, f"#{number} is blamed for the cancelled tests of others")
        elif why.startswith("it conflicts"):
            merge = ("git", "merge-tree", "--write-tree", self.main(), change.head)
            expect(fails(*merge, cwd=self.home) or fails(*merge, cwd=self.root), f"#{number} does not conflict with main")
        elif "was added to it after it was queued" in why:
            expect(change.head not in self.queued.get(number, ()), f"#{number} is sent back, although {change.head[:10]} was queued")
        elif "comes from a fork" in why:
            expect(change.fork and number not in self.added, f"#{number} is no stranger's, or was queued with its commit")
        else:
            expect(why == "taken out by hand" or (why == "it is a draft" and change.draft), f"#{number} is sent back: {why}")
        self.added.discard(number)

    def check_set_aside(self, queue, lane, why):
        self.note(f"-> {lane} is set aside: {why}")
        change = self.boss.forge.get(self.row(lane)["pr"])
        closed = "closed without merging" in why
        expect(change.state == "closed" if closed else not change.has("queue"), f"{lane} is set aside, but nobody did that")

    def check_pause(self, queue, why, by_hand=False):
        self.note(f"-> the queue pauses: {why[:100]}")
        if "does not pass its own checks" in why:
            expect("cancelled" in why or not all(map(self.is_green, self.mains[-3:])), "the queue pauses, but main is green")
        elif "does not accept" in why:
            expect(self.refusals >= 3, f"the queue pauses after {self.refusals} failed landings")
        else:
            expect(by_hand, f"the queue pauses: {why}")

    def count_lost(self, queue, batch, detail):
        for member in batch.members:
            self.lost[member["n"], member["head"]] += 1

    def labels_count_now(self):
        """Whoever sets a label queues the commit that the queue finds when it looks next. That is about to happen."""
        for number in self.labelled:
            change = self.boss.forge.get(number)
            if change.has("queue") and not change.fork:
                self.queued.setdefault(number, set()).add(change.head)
        return set(self.labelled)

    def check_main(self, before):
        """Only what somebody queued has landed, and only what was tested as exactly this commit."""
        after = self.main()
        if after == before:
            return
        expect(not fails("git", "merge-base", "--is-ancestor", before, after, cwd=self.home), "main has lost a commit")
        log = git("log", "--first-parent", "--format=%H %P|%s", f"{before}..{after}", cwd=self.home).splitlines()
        landed = [line.partition("|") for line in log if line.split()[0] not in self.by_hand]
        for hashes, _, title in landed:
            commit, *parents = hashes.split()
            number = re.match(r"Merge #(\d+): ", title)
            expect(number and len(parents) == 2, f"{commit[:10]} is on main, and nobody knows why: {title}")
            expect(parents[1] in self.queued.get(int(number[1]), ()), f"{parents[1][:10]} of #{number[1]} landed, but nobody queued it")
        if landed:
            tip = landed[0][0].split()[0]
            expect(self.tested.get(tip) == "success", f"{tip[:10]} landed, but its test did not pass")
            self.note(f"-> main moves to {tip[:10]}")

    # ---- the conductor, and the tests of the commits that it makes

    def conduct(self):
        """One pass of the conductor. In the time of surprises it may die, or GitHub may not answer it."""
        self.forward(0.05)
        labelled = self.labels_count_now()
        before, refusals = self.main(), self.refusals
        self.mains.append(before)
        queue, luck = self.queue(self.conductor), 1 if self.calm else self.random.random()
        self.excused = False
        if luck < 0.45:
            self.fault = "death" if luck < 0.35 else "network"
            self.fuse = self.random.randint(1, self.random.choice((10, 60, 250)))
        try:
            for _ in range(10):
                if not queue.step():
                    break
            self.fuse = None
            self.conductor.advance()
            self.labelled -= labelled  # it has looked, so a commit that comes from now on is too late
        except Died:
            self.note("the conductor dies")
            self.conductor = self.app()
        except LaneError as error:
            self.note(f"the step fails: {error}")
            again = "the next step tries again" in str(error) and self.refusals > refusals
            expect(self.excused or again, f"a step fails for no reason: {error}")
        self.fuse = None
        # One that died or failed may have looked before that: then the commit is written down, and a later one is too late as well.
        self.labelled -= {number for number in labelled if self.boss.store.one("SELECT 1 FROM queued WHERE number = ?", number)}
        self.check_main(before)
        self.under_test()

    def results(self):
        return self.github.check_runs if self.named else self.github.runs

    def under_test(self):
        if self.mode == "github":
            commits = sorted({self.github.branch(name) for name in self.github.queue_branches()})
            for commit in commits:  # GitHub lists a run soon after the push, long before it ends
                self.results().setdefault(commit, [run_of("tests", None)])
            return [commit for commit in commits if not self.results()[commit][0]["conclusion"]]
        wanted = self.boss.store.get("queue_check", {}).get("commit")
        return [wanted] if wanted in self.running else []

    def tests_end(self):
        for commit in self.under_test():
            if self.calm or self.random.random() < 0.8:
                cancelled = not self.calm and self.random.random() < 0.2
                self.answer(commit, "cancelled" if cancelled else "success" if self.is_green(commit) else "failure")

    def answer(self, commit, conclusion):
        self.note(f"the test of {commit[:10]}: {conclusion}")
        self.tested[commit] = conclusion
        if self.mode == "github":
            self.results()[commit] = [run_of("tests", conclusion, len(self.tested))]
            return
        self.running.discard(commit)
        if conclusion != "cancelled":  # otherwise its process has died without a word
            jobs.keep_receipt(self.boss.store, "queue", commit, "a tree", conclusion == "success", {"log": "queue.log"})

    # ---- sessions

    def session_works(self):
        """A session takes a new lane, or one that came back, and queues what it has done."""
        ready = [row["id"] for row in self.boss.store.all("SELECT id FROM lanes WHERE state IN ('waiting', 'released', 'resume')")]
        if not ready:
            return
        self.serial += 1
        app, held = self.take(lane := self.random.choice(ready), f"s-{self.serial}")
        folder, again = app.repo.worktree(lane), self.row(lane)["pr"]
        for branch in (f"origin/lane/{lane}", "origin/main" if self.remote else "main") if again else ():
            if self.remote:
                git("fetch", "--quiet", "origin", cwd=folder)
            if not fails("git", "rev-parse", "--quiet", "--verify", branch, cwd=folder):
                git("merge", "--quiet", "--no-edit", "-X", "ours", branch, cwd=folder)
        files = {f"facts/{lane}.txt": f"{self.random.choice((0, 1))}\n"} if again else self.some_files(lane)
        self.write(app, lane, {**files, f"work-{self.serial}.txt": "x\n"})
        self.mark_tested(app, lane)
        try:
            pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, held, f"Work of {lane}", BODY)
            number, head = self.row(lane)["pr"], app.repo.rev("HEAD", cwd=folder)
            self.queued.setdefault(number, set()).add(head)
            state = pulls.queue(app.cfg, app.store, app.repo, app.forge, held).state
            self.labelled.discard(number)
            self.note(f"{lane} queues #{number} with {head[:10]}" + (", but it is merged already" if state == "merged" else ""))
        except LaneError as error:  # it is a draft, for example
            self.note(f"the session of {lane} is refused: {error}")
            lanes.end(app.store, held, lanes.PAUSED, "refused")
        app.advance()

    def orchestrator_resumes(self):
        for row in self.boss.store.all("SELECT id FROM lanes WHERE state = 'paused'"):
            self.note(f"{row['id']} goes on")
            lanes.resume(self.boss.store, row["id"], "go on")

    def batch_closes(self):
        """What the end of a batch does to the queue: every event is gone, and the queue goes on."""
        self.note("the events are gone, as after a closed batch")
        self.boss.store.run("DELETE FROM events")

    # ---- people

    def main(self):
        return git("rev-parse", "main", cwd=self.home).strip()

    def some_files(self, name):
        """One number, which may be too much together with the others, and now and then a file that conflicts."""
        files = {f"facts/{name}.txt": f"{self.random.choice((0, 1, 1, 2, 3, 5, 6, 12))}\n"}
        return {**files, "shared.txt": f"from {name}\n"} if self.random.random() < 0.15 else files

    def some_pull(self):
        changes = [self.boss.forge.get(number) for number in self.numbers()]
        opened = [change for change in changes if change.state == "open"]
        return self.random.choice(opened) if opened else None

    def numbers(self):
        if self.mode == "github":
            return list(self.github.pulls)
        return [row["number"] for row in self.boss.store.all("SELECT number FROM changes ORDER BY number")]

    def commit(self, branch, files):
        """A person commits to a branch: from a clone if there is a remote that counts, or else where it is checked out."""
        self.serial += 1
        if self.mode == "github" or (branch == "main" and self.remote):
            return GitHub.commit(types.SimpleNamespace(bare=self.bare, branch=lambda name: self.branch_at(self.bare, name)), branch, files)
        folder = self.root if branch == "main" else self.root.parent / f"people-{branch}"
        if branch.startswith("lane/"):
            folder = self.boss.repo.worktree(branch.removeprefix("lane/"))
        if not folder.exists():
            exists = self.branch_at(self.root, branch)
            git("worktree", "add", "--quiet", *([] if exists else ["-b", branch]), str(folder), branch if exists else "main", cwd=self.root)
        for name, text in files.items():
            (folder / name).write_text(text, encoding="utf-8", newline="\n")
        git("add", *files, cwd=folder)
        git(*PERSON, "commit", "--quiet", "--allow-empty", "-m", "by hand", "--", *files, cwd=folder)
        return git("rev-parse", "HEAD", cwd=folder).strip()

    def branch_at(self, where, name):
        done = subprocess.run(["git", "rev-parse", "--verify", "-q", f"refs/heads/{name}"], cwd=where, capture_output=True, text=True)
        return done.stdout.strip()

    def on_main_by_hand(self, commit, what):
        self.by_hand.add(commit)
        self.mains.append(commit)
        self.note(f"somebody {what} main: {commit[:10]}")

    def person_pushes(self):
        self.on_main_by_hand(self.commit("main", {f"hotfix-{self.serial}.txt": "x\n"}), "pushes to")

    def person_breaks(self):
        self.on_main_by_hand(self.commit("main", {"facts/base.txt": "11\n"}), "breaks")

    def person_repairs(self):
        names = git("ls-tree", "-r", "--name-only", "main", "facts/", cwd=self.home).split()
        self.on_main_by_hand(self.commit("main", dict.fromkeys(names, "0\n")), "repairs")

    def stranger_opens(self):
        """A pull request without a lane, from this repository or from a fork."""
        self.serial += 1
        name = f"person-{self.serial}"
        self.commit(name, self.some_files(name))
        number = self.boss.forge.create(name, f"Change {name}", "").number
        fork = self.mode == "github" and self.random.random() < 0.4
        if fork:
            self.github.pulls[number]["from"] = "somebody/r"
        self.note(f"#{number} is opened" + (" from a fork" if fork else ""))
        self.set_label(self.boss.forge.get(number))

    def person_labels(self):
        if change := self.some_pull():
            self.set_label(change)

    def set_label(self, change):
        if not change.has("queue"):
            self.note(f"#{change.number} gets the label")
            self.last_label = change.number
            self.boss.forge.label(change.number, add=("queue",))
            if not self.boss.store.one("SELECT 1 FROM queued WHERE number = ?", change.number):  # it does not know that it was off
                self.labelled.add(change.number)

    def person_takes_out(self):
        if change := self.some_pull():
            self.note(f"#{change.number} loses the label")
            self.boss.forge.label(change.number, remove=("queue",))
            self.labelled.discard(change.number)
            self.added.discard(change.number)

    def person_closes(self):
        if change := self.some_pull():
            self.note(f"#{change.number} is closed")
            self.boss.forge.close(change.number)

    def person_drafts(self):
        if self.mode == "github" and (change := self.some_pull()):
            self.note(f"#{change.number} is a draft: {not change.draft}")
            self.github.pulls[change.number]["draft"] = not change.draft

    def commit_comes(self):
        """Somebody pushes to a pull request, often to the one that was labelled last: that is when it matters most."""
        change = self.some_pull()
        if self.last_label and self.random.random() < 0.6:
            change = self.boss.forge.get(self.last_label)
        if change and change.state == "open":
            commit = self.commit(change.branch, {f"late-{self.serial}.txt": "x\n"})
            self.note(f"{commit[:10]} comes to #{change.number}")

    def person_merges(self):
        change = self.some_pull()
        if not change:
            return
        folder, squash = self.root, self.mode == "github" and self.random.random() < 0.5
        if self.remote:
            folder = self.root.parent / "merges"
            if not folder.exists():
                git("clone", "--quiet", str(self.bare), str(folder), cwd=self.root.parent)
            git("fetch", "--quiet", str(self.root if self.mode == "local" else self.bare), change.head, cwd=folder)
            git("fetch", "--quiet", "origin", cwd=folder)
            git("checkout", "--quiet", "-B", "main", "origin/main", cwd=folder)
        how = ["--squash"] if squash else ["--no-ff", "-m", f"by hand, #{change.number}"]
        if fails("git", *PERSON, "merge", "--quiet", *how, change.head, cwd=folder):
            git("reset", "--quiet", "--hard", cwd=folder)
            return
        if squash:
            git(*PERSON, "commit", "--quiet", "--allow-empty", "-m", f"squashed #{change.number}", cwd=folder)
        if self.remote:
            git("push", "--quiet", "origin", "main", cwd=folder)
        self.on_main_by_hand(self.main(), f"{'squashes' if squash else 'merges'} #{change.number} into")
        if self.mode == "github":
            merged = {"state": "closed", "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": self.main()}
            self.github.pulls[change.number].update(merged)

    def command(self):
        """The orchestrator uses `lane mq ...`."""
        queue, change = self.queue(self.boss), self.some_pull()
        what = self.random.choice(("add", "add", "drop", "first", "pause", "resume", "resume"))
        try:
            if what == "pause":
                queue.pause("by hand", by_hand=True)
            elif what == "resume":
                queue.resume()
            elif not change:
                return
            elif what == "add":
                self.queued.setdefault(change.number, set()).add(queue.add(change.number))
                self.labelled.discard(change.number)
                self.added.add(change.number)
            elif what == "drop":
                queue.bounce(change.number, "taken out by hand")
            else:
                self.labelled -= self.labels_count_now()  # this looks too
                queue.put_first(change.number)
            self.note(f"lane mq {what}" + (f" {change.number}" if what in ("add", "drop", "first") else ""))
        except LaneError as error:
            self.note(f"lane mq {what} is refused: {error}")

    # ---- the end

    def come_to_an_end(self):
        store, quiet = self.boss.store, 0
        for _ in range(200):
            before = len(self.said)
            self.conduct()
            self.tests_end()
            self.forward(1.1)
            if why := store.get("queue_paused"):
                told = any(event["key"] == "queue-paused" for event in inbox.pending(store))
                expect(told or why == "by hand", f"the queue is paused, and nobody was told: {why}")
                if not self.is_green(self.main()):
                    self.person_repairs()
                self.queue(self.boss).resume()
                self.note("lane mq resume")
            quiet = quiet + 1 if before == len(self.said) else 0
            if quiet > 20:
                break
        else:
            raise Broken("it does not come to an end")
        changes = {number: self.boss.forge.get(number) for number in self.numbers()}
        left = [number for number, change in changes.items() if change.state == "open" and change.has("queue")]
        expect(not left, f"these are queued for ever: {left}")
        left = [number for number, change in changes.items() if change.state == "open" and change.has(pulls.TESTING)]
        expect(not left, f"these are still labelled as being tested: {left}")
        for table in ("lanes WHERE state = 'queued'", "batches WHERE state = 'testing'", "queued"):
            expect(not store.one(f"SELECT 1 FROM {table}"), f"something is left in {table}")
        left = git("for-each-ref", "--format=%(refname)", "refs/lanecrew", cwd=self.root).split()
        left += self.github.queue_branches() if self.mode == "github" else []
        expect(not left, f"these branches are left: {left}")
        for row in store.all("SELECT * FROM lanes WHERE pr IS NOT NULL"):
            heads = self.queued.get(row["pr"], ())
            merged = changes[row["pr"]].state == "merged"
            landed = merged or any(not fails("git", "merge-base", "--is-ancestor", head, "main", cwd=self.home) for head in heads)
            expect(landed or row["state"] != lanes.DONE, f"{row['id']} is done, but #{row['pr']} is not on main")
            expect(not merged or row["state"] == lanes.DONE or row["landed"], f"#{row['pr']} is on main, but {row['id']} does not know")


def main():
    first, many, verbose = int(sys.argv[1]), int(sys.argv[2]), "-v" in sys.argv
    broken, landings, begun = [], 0, time.time()
    for number in range(first, first + many):
        world = World(number, verbose)
        try:
            world.setUp()
            world.happen()
        except Exception as error:
            broken.append(number)
            print(f"\n==== {number}: {error if isinstance(error, Broken) else traceback.format_exc()}")
            print("\n".join(f"    {line}" for line in world.said[-40:]), flush=True)
        finally:
            world.doCleanups()
        landings += sum(line.startswith("-> main moves") for line in world.said)
    print(f"{many} histories, {landings} landings, {time.time() - begun:.0f} s, broken: {broken or 'none'}")
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main())
