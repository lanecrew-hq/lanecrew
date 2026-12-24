"""GitHub mode against a GitHub in memory. Its answers have the shapes of the real REST API; its branches are real ones."""

import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qsl, unquote

from lanecrew import config, forge, inbox, jobs, lanes, mergequeue, orchestrator, pulls
from lanecrew.errors import FAILED, LaneError
from lanecrew.forge import GitHubForge, LocalForge
from lanecrew.mergequeue import MergeQueue
from lanecrew.repo import Repo, github_slug

from support import BODY, ProjectTest, git

NOT_STARTED = (  # GitHub's own words
    "The job was not started because recent account payments have failed or your spending limit needs to be increased. Please check the "
    "'Billing & plans' section in your settings"
)


class GitHub:
    """The part of GitHub that lanecrew talks to. A pull request is merged once its head is on main, as on the real one."""

    def __init__(self, bare):
        self.bare = bare
        self.pulls, self.labels, self.comments, self.reviews, self.runs, self.check_runs = {}, {}, [], {}, {}, {}
        self.notes = {}  # what GitHub writes to a check run: {its id: [message]}
        self.notices_merges = True

    def branch(self, name):
        done = subprocess.run(["git", "rev-parse", "--verify", "-q", f"refs/heads/{name}"], cwd=self.bare, capture_output=True, text=True)
        return done.stdout.strip()

    def queue_branches(self):
        return git("for-each-ref", "--format=%(refname:short)", "refs/heads/queue", cwd=self.bare).split()

    def ci(self, conclusion):
        """Report on the one queue branch that has no result yet."""
        (commit,) = {self.branch(name) for name in self.queue_branches()} - set(self.runs)
        self.runs[commit] = [run_of("tests", conclusion, len(self.runs) + 1)]

    def commit(self, branch, files, message="from elsewhere"):
        """Someone with a clone of their own adds a commit to a branch, or makes the branch."""
        work = Path(self.bare).parent / f"clone-{branch.replace('/', '-')}"
        if not work.exists():
            git("clone", "--quiet", str(self.bare), str(work), cwd=self.bare.parent)
        git("fetch", "--quiet", "origin", cwd=work)
        git("checkout", "--quiet", "-B", branch, f"origin/{branch}" if self.branch(branch) else "origin/main", cwd=work)
        for name, content in files.items():
            (work / name).write_text(content, encoding="utf-8", newline="\n")
        git("add", ".", cwd=work)
        git("-c", "user.name=P", "-c", "user.email=p@example.invalid", "commit", "-q", "--allow-empty", "-m", message, cwd=work)
        git("push", "--quiet", "origin", branch, cwd=work)
        return self.branch(branch)

    def pull(self, number):
        stored = self.pulls[number]
        head = self.branch(stored["head"]) or stored["last"]
        if head != stored["last"]:  # the last commit of each pull request can be fetched, also when it comes from a fork
            git("update-ref", f"refs/pull/{number}/head", head, cwd=self.bare)
            stored["last"] = head
        landed = subprocess.run(["git", "merge-base", "--is-ancestor", head, "main"], cwd=self.bare).returncode == 0
        if landed and self.notices_merges and stored["state"] == "open":
            stored.update(state="closed", merged_at="2026-01-01T00:00:00Z", merge_commit_sha=self.branch("main"))
        return {
            **{"number": number, "merged_at": None, "draft": False, "html_url": f"https://github.com/o/r/pull/{number}"},
            **stored,
            "head": {"ref": stored["head"], "sha": head, "repo": {"full_name": stored.get("from", "o/r")}},
            "base": {"ref": stored["base"], "repo": {"full_name": "o/r"}},
            "labels": [{"name": name} for name in self.labels.get(number, [])],
        }

    def api(self, path, method="GET", fields=None, missing_ok=False):
        path, _, query = path.partition("?")
        query, parts = dict(parse_qsl(query)), [unquote(part) for part in path.split("/")]
        if path == "pulls" and method == "POST":
            number = len(self.pulls) + 1
            self.pulls[number] = {**fields, "state": "open", "last": ""}
            return self.pull(number)
        if path == "pulls":
            owner, _, branch = query["head"].partition(":")
            assert (owner, query["state"]) == ("o", "open")
            return [pull for pull in map(self.pull, self.pulls) if pull["head"]["ref"] == branch and pull["state"] == "open"]
        if parts[0] == "pulls" and parts[-1] == "reviews":
            return self.reviews.get(int(parts[1]), [])
        if parts[0] == "pulls" and method == "PATCH":
            self.pulls[int(parts[1])].update(fields)
            return self.pull(int(parts[1]))
        if parts[0] == "pulls":
            return self.pull(int(parts[1])) if int(parts[1]) in self.pulls else None
        if path == "issues":
            rows = [{"number": n, "pull_request": {}} for n in self.pulls if query["labels"] in self.labels.get(n, [])]
            return [{"number": 99}, *reversed(rows)]  # the newest first, and an issue with the same label, which is no pull request
        if parts[0] == "issues" and parts[2] == "comments":
            self.comments.append((int(parts[1]), fields["body"]))
        elif parts[0] == "issues" and method == "POST":
            self.labels.setdefault(int(parts[1]), [])[:] = {*self.labels.get(int(parts[1]), []), *fields["labels"]}
        elif parts[0] == "issues" and method == "DELETE":
            names = self.labels.get(int(parts[1]), [])
            assert missing_ok or parts[3] in names
            self.labels[int(parts[1])] = [name for name in names if name != parts[3]]
        elif path == "actions/runs":
            return {"workflow_runs": self.runs.get(query["head_sha"], [])}
        elif parts[0] == "commits":
            if parts[1] in self.check_runs or self.knows(parts[1]):
                return {"check_runs": self.check_runs.get(parts[1], []), "statuses": []}
            if not missing_ok:
                raise LaneError(f"GitHub refused {method} {path}: gh: No commit found for SHA: {parts[1]} (HTTP 422)", FAILED)
        elif parts[0] == "check-runs" and parts[2] == "annotations":
            return [{"message": words} for words in self.notes[int(parts[1])]]
        else:
            raise AssertionError(f"lanecrew asked for {method} {path}")

    def knows(self, commit):
        return subprocess.run(["git", "cat-file", "-e", commit], cwd=self.bare, capture_output=True).returncode == 0


def run_of(name, conclusion, number=1, event="push", branch="queue/1"):
    """A workflow run, or a check run, as GitHub describes it. Without a conclusion it still runs."""
    status = "completed" if conclusion else "in_progress"
    row = {"id": number, "name": name, "path": f".github/workflows/{name}.yml", "event": event, "html_url": f"https://ci/{number}"}
    return {**row, "head_branch": branch, "status": status, "conclusion": conclusion, "output": {"annotations_count": 0}}


class GitHubTest(ProjectTest):
    mode = "github"
    remote = True

    def setUp(self):
        super().setUp()
        self.clock.stop()
        self.github = GitHub(self.bare)

    def ci(self, conclusion):
        """CI reports on what is tested, long enough after the push that every workflow has started."""
        self.github.ci(conclusion)
        self.clock.forward(minutes=1.1)

    def app(self, session=""):
        app = super().app(session)
        app.repo.remote_url = "https://github.com/o/r.git"
        app.forge.api = self.github.api
        return app

    def queue(self, app):
        return MergeQueue(app.cfg, app.store, app.repo, app.forge)


class Landing(GitHubTest):
    def test_the_whole_way(self):
        self.plan("A", "B")
        self.deliver("A", {"facts/a.txt": "3\n"})
        app = self.deliver("B", {"facts/b.txt": "4\n"})
        queue = self.queue(app)
        self.assertTrue(queue.step())
        (branch,) = self.github.queue_branches()
        self.assertEqual(self.github.branch(branch), queue.current().head)
        self.assertEqual(sorted(self.github.labels[1]), ["queue", "queue-testing"])
        self.assertFalse(queue.step())  # CI has not reported yet
        self.github.ci("success")
        self.assertFalse(queue.step())  # and within the first minute, another workflow may still start
        self.clock.forward(minutes=1.1)
        tested = queue.current().head
        self.assertTrue(queue.step())
        self.assertEqual(self.github.branch("main"), tested)
        self.assertEqual((self.state("A"), self.state("B")), (lanes.DONE, lanes.DONE))
        self.assertEqual((self.github.labels[1], self.github.queue_branches()), ([], []))
        self.assertIn((1, f"Landed on main as {tested[:10]}. Tested together with #2."), self.github.comments)
        self.assertEqual(self.github.pull(2)["merged_at"], "2026-01-01T00:00:00Z")

    def test_red_goes_back_with_a_link_to_the_run(self):
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        queue = self.queue(app)
        queue.step()
        self.ci("failure")
        self.assertFalse(queue.step())  # first it has main tested by itself
        self.assertEqual((self.state("A"), len(self.github.queue_branches())), (lanes.QUEUED, 2))
        self.ci("success")
        queue.step()
        self.assertEqual((self.state("A"), self.github.labels[1]), (lanes.RESUME, [pulls.BOUNCED]))
        self.assertIn("tests.yml: https://ci/1", self.row("A")["reason"])
        self.assertIn("Sent back by the queue", self.github.comments[-1][1])
        self.assertEqual(self.github.queue_branches(), [])

    def test_the_queue_is_shown_in_its_own_order(self):
        self.plan("A", "B")
        self.deliver("A", {"facts/a.txt": "3\n"})
        app = self.deliver("B", {"facts/b.txt": "4\n"})
        self.assertEqual([change.number for change in app.forge.queued()], [2, 1])
        queue = self.queue(app)
        self.assertEqual([change.number for change in queue.listed()], [1, 2])
        queue.put_first(2)
        self.assertEqual([change.number for change in queue.listed()], [2, 1])
        queue.step()
        self.assertEqual((queue.current().numbers, [change.number for change in queue.listed()]), ("#2", [2, 1]))

    def test_a_step_that_died_before_its_push_is_finished_by_the_next_one(self):
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        queue = self.queue(app)
        app.cfg.queue.checks = ["test"]  # with these, GitHub is asked about a commit that it does not know yet
        with mock.patch.object(Repo, "publish", side_effect=OSError("no network")):
            with self.assertRaises(OSError):
                queue.step()
        self.assertEqual(self.github.queue_branches(), [])
        queue.step()
        self.assertEqual(len(self.github.queue_branches()), 1)

    def test_a_person_is_told_when_no_checks_appear(self):
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        queue = self.queue(app)
        queue.step()
        queue.step()
        self.assertEqual(inbox.pending(app.store), [])
        self.clock.forward(minutes=11)
        queue.step()
        self.assertIn("Does a workflow run on pushes to queue/**?", inbox.pending(app.store)[-1]["text"])

    def test_a_title_that_would_keep_ci_from_starting(self):
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        self.github.pulls[1]["title"] = "Fix a typo [Skip CI]"
        self.queue(app).step()
        (branch,) = self.github.queue_branches()
        self.assertEqual(git("log", "-1", "--format=%s", branch, cwd=self.bare).strip(), "Merge #1: Fix a typo (Skip CI)")

    def test_a_pull_request_without_a_lane_lands_too_and_a_draft_does_not(self):
        app = self.plan("A")
        for name in ("person", "draft"):
            self.github.commit(name, {})
            number = app.forge.create(name, f"From a {name}", "").number
            app.forge.label(number, add=("queue",))
        self.github.pulls[2]["draft"] = True
        queue = self.queue(app)
        queue.step()
        self.assertEqual((queue.current().numbers, self.github.labels[2]), ("#1", [pulls.BOUNCED]))

    def test_a_label_does_not_queue_what_comes_from_a_fork(self):
        """Its author may add a commit after a person has read it and before the conductor looks."""
        app = self.plan("A")
        read = self.github.commit("typo", {"docs.txt": "a harmless change\n"})
        app.forge.create("typo", "Fix a typo", "")
        self.github.pulls[1]["from"] = "somebody/r"
        app.forge.label(1, add=("queue",))
        queue = self.queue(app)
        queue.step()
        self.assertEqual((queue.current(), self.github.labels[1]), (None, [pulls.BOUNCED]))
        self.assertIn("`lane mq add 1` queues it as it is at that moment", self.github.comments[-1][1])
        with self.assertRaisesRegex(LaneError, f"The last commit of #1 is {read[:10]}, not 1234567"):
            queue.add(1, "1234567")
        self.assertEqual(queue.add(1, read[:7].upper()), read)
        queue.step()
        self.assertEqual((queue.current().numbers, queue.current().members[0]["head"]), ("#1", read))

    def test_a_pull_request_that_github_left_open_is_closed(self):
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        self.github.notices_merges = False
        queue = self.queue(app)
        queue.step()
        self.ci("success")
        queue.step()
        self.assertEqual(self.github.pulls[1]["state"], "open")
        self.clock.forward(minutes=3)
        queue.step()
        self.assertEqual(self.github.pulls[1]["state"], "closed")


class Surprises(GitHubTest):
    def one_under_test(self):
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        queue = self.queue(app)
        queue.step()
        return app, queue

    def test_a_commit_that_arrives_in_the_moment_of_the_landing(self):
        app, queue = self.one_under_test()
        self.ci("success")
        checks = app.forge.checks

        def too_late(commit):  # the queue has just looked at the pull request, and is about to push
            app.forge.checks = checks
            self.late = self.github.commit("lane/A", {"facts/a.txt": "2\n"})
            return checks(commit)

        app.forge.checks = too_late
        queue.step()
        self.assertEqual((self.state("A"), git("show", "main:facts/a.txt", cwd=self.bare)), (lanes.DONE, "3\n"))
        self.clock.forward(minutes=3)
        queue.step()
        self.assertIn(f"Pull request #1 has landed, but {self.late[:10]} was added to it too late", self.events()[-1])
        self.assertEqual(self.github.pulls[1]["state"], "open")
        self.assertEqual(orchestrator.cleanup(app), ["A: worktree and branch removed"])
        self.assertEqual(self.github.branch("lane/A"), self.late)  # GitHub's branch is the only place that has it

    def test_a_commit_that_comes_after_the_label_of_a_person(self):
        """Also while another batch is tested: the queue writes down at every step what is queued."""
        app, queue = self.one_under_test()
        self.github.commit("person", {"docs.txt": "a harmless change\n"})
        app.forge.create("person", "Fix a typo", "")
        queue.step()
        app.forge.label(2, add=("queue",))
        queue.step()
        self.assertTrue(app.store.one("SELECT 1 FROM history WHERE text LIKE '%#2 got its label by hand, and is queued with%'"))
        late = self.github.commit("person", {"docs.txt": "nobody has read this\n"})
        self.ci("success")
        self.run_queue(queue)
        self.assertEqual((self.state("A"), self.github.labels[2]), (lanes.DONE, [pulls.BOUNCED]))
        self.assertIn(f"{late[:10]} was added to it after it was queued", self.github.comments[-1][1])

    def test_a_pull_request_that_github_misses_for_a_moment(self):
        """Which commit was queued is not forgotten then. Otherwise a later one would take its place."""
        for missed in ({"pages": []}, {"pages": [], "get": None}):
            with self.subTest(missed):
                self.setUp()
                app, queue = self.one_under_test()
                self.github.commit("lane/A", {"facts/a.txt": "2\n"})
                self.clock.forward(minutes=5)
                with mock.patch.multiple(app.forge, **{name: mock.Mock(return_value=answer) for name, answer in missed.items()}):
                    queue.step()
                self.run_queue(queue)
                self.assertEqual((self.state("A"), "facts/a.txt" in self.on_main()), (lanes.RESUME, False))
                self.assertIn("was added to it after it was queued", self.row("A")["reason"])

    def test_a_pull_request_that_becomes_a_draft_or_changes_its_target(self):
        for change in ({"draft": True}, {"base": "release"}):
            with self.subTest(change):
                self.setUp()
                app, queue = self.one_under_test()
                self.github.pulls[1].update(change)
                self.ci("success")
                queue.step()
                self.assertNotIn("facts/a.txt", self.on_main())
                queue.step()
                self.assertEqual(self.state("A"), lanes.RESUME)

    def test_a_comment_that_cannot_be_written_stops_nothing(self):
        app, queue = self.one_under_test()
        app.forge.comment = mock.Mock(side_effect=LaneError("GitHub did not answer within a minute"))
        self.ci("failure")
        queue.step()
        self.ci("success")
        queue.step()
        self.assertEqual((self.state("A"), self.github.labels[1]), (lanes.RESUME, [pulls.BOUNCED]))
        self.assertIn("the checks failed", self.row("A")["reason"])

    def test_main_that_moves_faster_than_ci(self):
        app, queue = self.one_under_test()
        for number in range(3):
            self.github.commit("main", {"people.txt": f"{number}\n"})
            queue.step()  # dropped
            queue.step()  # on top of the new main
            self.clock.forward(minutes=25)
            queue.step()
        text = self.events()[-1]
        self.assertIn("The merge queue has had no result for 1 h 15 min. It tests #1", text)
        self.assertIn("main moved 3 times meanwhile", text)
        self.ci("success")
        queue.step()
        self.assertEqual((self.state("A"), self.events()), (lanes.DONE, []))

    def test_branches_that_could_not_be_removed_go_later(self):
        app, queue = self.one_under_test()
        self.ci("success")
        with mock.patch.object(Repo, "unpublish", return_value=False):  # the network fails at that moment, and once more later
            queue.step()
            self.clock.forward(minutes=3)
            queue.step()
        self.assertEqual((self.state("A"), len(self.github.queue_branches())), (lanes.DONE, 1))
        self.clock.forward(minutes=3)
        queue.step()
        self.assertEqual(self.github.queue_branches(), [])
        self.assertEqual(git("for-each-ref", "refs/lanecrew", cwd=self.root), "")

    def test_how_often_it_tries_to_remove_a_branch(self):
        app, queue = self.one_under_test()
        self.ci("success")
        tries = []
        with mock.patch.object(Repo, "unpublish", lambda repo, branch: tries.append(branch)):  # this remote never allows it
            queue.step()
            for _ in range(9):
                self.clock.forward(minutes=3)
                queue.step()
        self.assertEqual(len(tries), 1 + mergequeue.SWEEPS)
        self.assertEqual(git("for-each-ref", "refs/lanecrew", cwd=self.root), "")
        self.assertIsNone(app.store.get("queue_left"))

    def test_a_branch_that_never_reached_the_remote(self):
        """The conductor died before it pushed that one. A branch that is not there needs no second try."""
        app, queue = self.one_under_test()
        app.repo.git("update-ref", "refs/lanecrew/queue/never-pushed", "HEAD")
        app.store.set("queue_left", {"queue/gone-since": 2})
        self.clock.forward(minutes=3)
        queue.step()
        self.assertEqual(git("for-each-ref", "refs/lanecrew/queue/never-pushed", cwd=self.root), "")
        self.assertIsNone(app.store.get("queue_left"))

    def test_another_mode_while_a_batch_is_tested(self):
        app, queue = self.one_under_test()
        app.cfg.queue.mode = "manual"
        self.queue(app).step()
        self.assertEqual((queue.current(), self.github.queue_branches(), self.github.labels[1]), (None, [], ["queue"]))
        app.cfg.queue.mode = "github"
        queue.step()
        app.cfg.queue.mode = "local"
        MergeQueue(app.cfg, app.store, app.repo, LocalForge(app.cfg, app.repo, app.store)).step()
        self.assertEqual((queue.current(), self.github.queue_branches()), (None, []))

    def test_a_login_that_has_expired_fails_every_step(self):
        """Not only the first one: the conductor tells people when a step has failed for ten minutes."""
        for mode in ("github", "manual"):
            with self.subTest(mode):
                self.setUp()
                app, queue = self.one_under_test()
                app.cfg.queue.mode = mode
                app.forge.api = mock.Mock(side_effect=LaneError("gh: Bad credentials (HTTP 401)"))
                self.clock.forward(minutes=3)
                for _ in range(3):
                    with self.assertRaisesRegex(LaneError, "Bad credentials"):
                        self.queue(app).step()


class Blame(GitHubTest):
    settings = 'checks = ["unit"]\n'

    def setUp(self):
        super().setUp()
        self.plan("A")
        self.lane = self.deliver("A", {"facts/a.txt": "3\n"})
        self.its_queue = self.queue(self.lane)
        self.its_queue.step()

    def report(self, commit, *checks):
        self.github.check_runs[commit] = [run_of(name, conclusion) for name, conclusion in checks]

    def test_a_check_that_never_runs_is_nobodys_fault(self):
        """For example because its name in lanecrew.toml has a typo."""
        queue = self.its_queue
        self.report(queue.current().head, ("tests", "success"))
        self.assertFalse(queue.step())
        self.assertEqual(queue.current().probe, "")  # it may still come
        self.clock.forward(minutes=11)
        queue.step()
        self.report(queue.current().probe, ("tests", "success"))
        queue.step()
        self.clock.forward(minutes=11)
        queue.step()
        self.assertEqual(self.state("A"), lanes.QUEUED)
        self.assertIn("main does not pass its own checks (unit did not run)", self.lane.store.get("queue_paused"))

    def test_tests_that_github_does_not_start(self):
        queue, tested = self.its_queue, self.its_queue.current().head
        self.report(tested, ("unit", "failure"))
        self.github.check_runs[tested][0]["output"]["annotations_count"] = 1
        self.github.notes[1] = [NOT_STARTED]
        self.assertFalse(queue.step())
        self.assertEqual((queue.current(), self.state("A")), (None, lanes.QUEUED))
        self.assertEqual(self.lane.store.get("queue_paused"), f"GitHub did not start the tests (unit: {NOT_STARTED})")
        time.sleep(1.1)  # two within the same second would be the same commit
        queue.resume()
        queue.step()
        self.assertNotEqual(queue.current().head, tested)  # after the pause it is really tested again

    def test_a_workflow_that_only_starts_for_certain_files(self):
        """Then nothing tests main by itself, because that commit changes no files."""
        queue = self.its_queue
        self.report(queue.current().head, ("unit", "failure"))
        queue.step()
        self.assertTrue(queue.current().probe)
        self.clock.forward(minutes=5)
        self.assertFalse(queue.step())
        self.clock.forward(minutes=6)
        queue.step()
        self.assertEqual(self.state("A"), lanes.RESUME)

    def test_a_cancelled_test_of_main_is_repeated(self):
        queue = self.its_queue
        self.report(queue.current().head, ("unit", "failure"))
        queue.step()
        first = queue.current().probe
        self.report(first, ("unit", "cancelled"))
        with mock.patch.object(Repo, "unpublish", return_value=False):  # the new one takes the place of the old one also then
            self.assertFalse(queue.step())
        time.sleep(1.1)  # two within the same second would be the same commit
        queue.step()
        self.assertNotIn(queue.current().probe, ("", first))
        self.report(queue.current().probe, ("unit", "success"))
        queue.step()
        self.assertEqual(self.state("A"), lanes.RESUME)


class PeopleMerge(GitHubTest):
    mode = "manual"

    def test_a_squash_merge_finishes_the_lane_and_its_worktree_can_go(self):
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        self.assertFalse(self.queue(app).step())
        self.github.pulls[1].update(state="closed", merged_at="2026-01-01T00:00:00Z", merge_commit_sha="5" * 40)
        self.clock.forward(minutes=3)
        self.queue(app).step()
        self.assertEqual((self.state("A"), self.row("A")["landed"]), (lanes.DONE, "5" * 40))
        self.assertEqual(orchestrator.cleanup(app), ["A: worktree and branch removed"])
        self.assertEqual(self.github.branch("lane/A"), "")

    def test_a_merge_into_another_branch_is_no_landing(self):
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        merged = {"base": "release", "state": "closed", "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": "5" * 40}
        self.github.pulls[1].update(merged)
        self.clock.forward(minutes=3)
        self.queue(app).step()
        self.assertEqual((self.state("A"), self.row("A")["reason"]), (lanes.PAUSED, "pull request #1 was merged into release, not main"))
        lanes.resume(app.store, "A", "it has to go to main too")
        app, held = self.take("A", "s2")
        self.clock.forward(minutes=3)
        self.queue(app).step()
        self.assertEqual(inbox.take_messages(app.store, "A"), [])
        with self.assertRaisesRegex(LaneError, "run `lane pr` first"):
            pulls.queue(app.cfg, app.store, app.repo, app.forge, held)
        self.assertEqual(pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, held, "Again", BODY).number, 2)

    def test_only_a_review_of_the_present_version_counts(self):
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        head = self.github.branch("lane/A")

        def review(state, commit, who="ann", association="MEMBER"):
            return {"commit_id": commit, "state": state, "user": {"login": who}, "author_association": association}

        reviews = self.github.reviews[1] = [review("CHANGES_REQUESTED", "older"), review("COMMENTED", head)]
        self.assertFalse(app.forge.changes_requested(1, head))
        reviews.append(review("CHANGES_REQUESTED", head))
        self.assertTrue(app.forge.changes_requested(1, head))
        reviews.append(review("APPROVED", head))
        self.assertFalse(app.forge.changes_requested(1, head))
        reviews.append(review("CHANGES_REQUESTED", head, "a passer-by", "NONE"))
        self.assertFalse(app.forge.changes_requested(1, head))


class Checks(unittest.TestCase):
    """What the checks on a commit add up to."""

    def verdict(self, wanted=(), runs=(), statuses=(), notes=()):
        hub = GitHubForge.__new__(GitHubForge)
        hub.cfg = config.Config(Path("."), config.merge({"queue": {"checks": list(wanted)}}))

        rows = [run_of(name, conclusion, number, *event) for number, (name, conclusion, *event) in enumerate(runs)]
        answers = {
            "actions/runs": {"workflow_runs": rows},
            "commits/abc/check-runs": {"check_runs": rows},
            "commits/abc/status": {"statuses": [{"context": c, "state": s, "target_url": None} for c, s in statuses]},
        }
        for number, words in enumerate(notes):
            rows[number]["output"]["annotations_count"] = 1
            answers[f"check-runs/{number}/annotations"] = [{"message": words}]
        hub.api = lambda path, missing_ok=False: answers[path.partition("?")[0]]
        return hub.checks("abc").state

    def test_every_workflow_counts_when_none_are_named(self):
        for runs, expected in (
            ([], "missing"),
            ([("a", "success"), ("b", None)], "pending"),
            ([("a", "success"), ("b", "skipped")], "green"),
            ([("b", "skipped")], "absent"),  # nothing was tested
            ([("a", "failure"), ("b", None)], "red"),
            ([("a", "cancelled"), ("b", "success")], "lost"),
            ([("a", "failure"), ("a", "success")], "green"),  # it was run again
            ([("a", "failure", "push"), ("a", "success", "pull_request")], "red"),  # that was not the same run again
            ([("a", "failure", "push", "one"), ("a", "success", "push", "two")], "red"),  # nor was this one
            ([("a", "failure"), ("a", "skipped")], "red"),
            ([("a", None), ("a", "skipped"), ("b", "success")], "pending"),
        ):
            self.assertEqual(self.verdict(runs=runs), expected, runs)

    def test_named_checks_must_all_be_there_and_green(self):
        two = ["unit", "ci/old"]
        for wanted, runs, statuses, expected in (
            (two, [("unit", "success")], [("ci/old", "success")], "green"),
            (two, [("unit", "success")], [("ci/old", "pending")], "pending"),
            (two, [("unit", "success")], [("ci/old", "error")], "red"),
            (two, [], [], "missing"),
            (two, [("unit", "success"), ("other", None)], [], "pending"),  # the other one may still come
            (two, [("unit", "success")], [], "absent"),
            (["unit"], [("unit", "success"), ("other", "failure")], [], "green"),
            (["unit"], [("unit", "skipped"), ("other", "success")], [], "absent"),
            (["unit"], [("build", "failure"), ("unit", "skipped")], [], "red"),  # a job that it needs has failed
            (["unit"], [("build", "cancelled"), ("unit", "skipped")], [], "lost"),
            (["unit"], [("unit", "failure"), ("unit", "success")], [], "red"),  # two workflows with a job of this name
            (["unit"], [("unit", None), ("unit", "success")], [], "pending"),
            (["unit"], [("unit", "skipped"), ("unit", "success")], [], "absent"),
        ):
            self.assertEqual(self.verdict(wanted, runs, statuses), expected, (wanted, runs, statuses))

    def test_jobs_that_were_not_started(self):
        two, skipped = [("unit", "failure"), ("lint", "failure")], [("build", "failure"), ("unit", "skipped")]
        failed, other = "2 tests failed", [("ci/old", "failure")]
        ran = "The test database was not started because its settings are wrong"  # a test says so, and not GitHub
        for wanted, runs, statuses, notes, expected in (
            ([], two, [], [NOT_STARTED, NOT_STARTED], "blocked"),
            ([], two, [], [NOT_STARTED, failed], "red"),  # one did run, and it says something about the change
            ([], two, [], [NOT_STARTED], "red"),
            (["unit"], two, [], [NOT_STARTED, failed], "blocked"),  # nobody asked for the other one
            (["unit"], two, [], [failed, NOT_STARTED], "red"),
            (["unit"], skipped, [], [NOT_STARTED], "blocked"),  # a job that it needs was not started
            (["unit"], skipped, [], [failed], "red"),
            (["ci/old"], two, other, [NOT_STARTED, NOT_STARTED], "red"),  # another CI system did run
            (["ci/old", "unit"], two, other, [NOT_STARTED, NOT_STARTED], "red"),
            ([], two[:1], [], [ran], "red"),
            (["unit"], two, [], [ran], "red"),
        ):
            self.assertEqual(self.verdict(wanted, runs, statuses, notes), expected, (wanted, runs, statuses, notes))


class Talking(unittest.TestCase):
    """The calls of `gh` itself."""

    def hub(self, host="github.com"):
        hub = GitHubForge.__new__(GitHubForge)
        hub.host, hub.slug = host, "o/r"
        return hub

    def answer(self, code=0, out="", err=""):
        done = subprocess.CompletedProcess([], code, out, err)
        return mock.patch.object(forge.subprocess, "run", return_value=done)

    def test_what_is_sent(self):
        with self.answer(out="{}") as run:
            self.hub("github.example.com").label(7, add=("queue",), remove=("a/b c",))
        first, second = (call.args[0] for call in run.call_args_list)
        self.assertEqual(first[:5], ["gh", "api", "--method", "POST", "repos/o/r/issues/7/labels"])
        self.assertIn("github.example.com", first)
        self.assertEqual(run.call_args_list[0].kwargs["input"], '{"labels": ["queue"]}')
        self.assertEqual(second[4], "repos/o/r/issues/7/labels/a%2Fb%20c")
        with self.answer(out="{}") as run:
            self.hub().api("")
        self.assertEqual(run.call_args.args[0][4], "repos/o/r")

    def test_what_comes_back(self):
        with self.answer(1, err="gh: Not Found (HTTP 404)"):
            self.assertIsNone(self.hub().get(1))
            with self.assertRaisesRegex(LaneError, "GitHub refused PATCH pulls/1: gh: Not Found"):
                self.hub().close(1)
        with mock.patch.object(forge.subprocess, "run", side_effect=FileNotFoundError):
            with self.assertRaisesRegex(LaneError, "is not installed"):
                self.hub().get(1)
        with self.answer(1, err="gh: No commit found for SHA: abc (HTTP 422)"):
            self.assertEqual(self.hub()._jobs("abc", closer=False), [])
        with self.answer(1, err="gh: Temporary Redirect (HTTP 307)"):
            with self.assertRaisesRegex(LaneError, "Was the repository renamed"):
                self.hub().comment(1, "x")

    def test_colours_of_a_person_do_not_get_into_the_answer(self):
        with mock.patch.dict(forge.os.environ, {"CLICOLOR_FORCE": "1"}), self.answer(out="{}") as run:
            self.hub().get(1)
        env = run.call_args.kwargs["env"]
        self.assertEqual((env.get("CLICOLOR_FORCE"), env["NO_COLOR"]), (None, "1"))

    def test_long_lists_are_read_to_the_end(self):
        hub = self.hub()
        rows = {1: list(range(100)), 2: list(range(100, 130))}
        hub.api = lambda path, missing_ok=False: rows[int(path.rsplit("=", 1)[1])]
        self.assertEqual(len(hub.pages("issues?state=open")), 130)

    def test_addresses(self):
        for url, expected in (
            ("https://github.com/o/r.git", ("github.com", "o/r")),
            ("git@github.com:o/r.git", ("github.com", "o/r")),
            ("ssh://git@github.example.com:2222/o/r", ("github.example.com", "o/r")),
            ("https://token@github.com/o/r/", ("github.com", "o/r")),
            ("/srv/git/r.git", ("", "")),
            ("D:/repos/o/r.git", ("", "")),
            ("", ("", "")),
        ):
            self.assertEqual(github_slug(url), expected, url)


class Settings(GitHubTest):
    def test_github_mode_without_github(self):
        app = super(GitHubTest, self).app()
        with self.assertRaisesRegex(LaneError, 'Set \\[queue\\] mode = "local"'):
            _ = app.forge

    def test_a_review_is_kept_for_the_lane(self):
        self.plan("A")
        app, held = self.take("A")
        self.write(app, "A", {"a.txt": "1"})
        pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, held, "T", BODY)
        head = pulls.record_review(app.store, app.repo, held, "HEAD", "ann", 0, 0, "")
        self.assertTrue(jobs.latest_receipt(app.store, "review", head))


if __name__ == "__main__":
    unittest.main()
