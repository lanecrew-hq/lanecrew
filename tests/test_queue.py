"""The merge queue on real Git repositories. Only the checks are played: they answer at once."""

import unittest
from unittest import mock

from lanecrew import inbox, jobs, lanes, orchestrator, pulls, worker
from lanecrew.errors import LaneError
from lanecrew.forge import Verdict
from lanecrew.mergequeue import MergeQueue
from lanecrew.repo import Repo

from support import BODY, ProjectTest, git


class Landing(ProjectTest):
    def test_two_lanes_land_as_the_one_commit_that_was_tested(self):
        self.plan("A", "B")
        self.deliver("A", {"facts/a.txt": "3\n"})
        app = self.deliver("B", {"facts/b.txt": "4\n"})
        queue = self.queue(app)
        self.assertTrue(queue.step())
        batch = queue.current()
        self.assertEqual((batch.numbers, self.on_main()), ("#1 #2", {"check.py", "facts/base.txt", "shared.txt"}))
        self.assertTrue(queue.step())
        self.assertEqual(git("rev-parse", "main", cwd=self.root).strip(), batch.head)
        self.assertLessEqual({"facts/a.txt", "facts/b.txt"}, self.on_main())
        self.assertEqual((self.state("A"), self.state("B")), (lanes.DONE, lanes.DONE))
        self.assertTrue((self.root / "facts" / "a.txt").exists())  # the checkout of main follows
        self.assertFalse(queue.step())

    def test_your_own_folder_when_main_moves_there(self):
        """What Git ignores there is yours too, and a habit of yours must not make a landing out of a merge that moved nothing."""
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n", "keys.txt": "from the lane\n"})
        with open(self.root / ".git" / "info" / "exclude", "a", encoding="utf-8") as file:
            file.write("keys.txt\n")
        (self.root / "keys.txt").write_text("mine", encoding="utf-8")
        git("config", "branch.main.mergeOptions", "--squash", cwd=self.root)
        queue = self.queue(app)
        queue.step()
        with self.assertRaisesRegex(LaneError, "main did not take the tested commit.*keys.txt"):
            queue.step()
        self.assertEqual((self.root / "keys.txt").read_text(encoding="utf-8"), "mine")
        (self.root / "keys.txt").unlink()
        self.run_queue(queue)
        self.assertEqual((self.state("A"), "facts/a.txt" in self.on_main()), (lanes.DONE, True))

    def test_another_branch_in_the_folder_of_main(self):
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        queue = self.queue(app)
        queue.step()
        git("switch", "--quiet", "--create", "other", cwd=self.root)
        with mock.patch.object(Repo, "_checked_out_at", return_value=self.root):  # main was there a moment ago
            with self.assertRaisesRegex(LaneError, "main has not moved. Is another branch checked out in "):
                queue.step()
        self.assertEqual(self.state("A"), lanes.QUEUED)

    def test_a_person_who_steps_in_at_the_last_moment(self):
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        queue = self.queue(app)
        queue.step()
        checks = app.forge.checks
        for steps_in in (lambda: queue.pause("wait", by_hand=True), lambda: queue.leave(1)):
            app.forge.checks = lambda commit, steps_in=steps_in: (steps_in(), checks(commit))[1]
            self.assertFalse(queue.step())
            self.assertNotIn("facts/a.txt", self.on_main())
            queue.resume()

    def test_a_red_batch_is_split_and_only_the_one_at_fault_goes_back(self):
        self.plan("A", "B", "C")
        for lane, number in (("A", 4), ("B", 2), ("C", 7)):  # 1 + 4 + 2 is fine, 7 more is not
            app = self.deliver(lane, {f"facts/{lane}.txt": f"{number}\n"})
        queue = self.queue(app)
        while queue.step():
            pass
        self.assertEqual([self.state(lane) for lane in "ABC"], [lanes.DONE, lanes.DONE, lanes.RESUME])
        self.assertNotIn("facts/C.txt", self.on_main())
        self.assertIn("the queue sent pull request #3 back: the checks failed", self.row("C")["reason"])
        self.assertIn(pulls.BOUNCED, app.forge.get(3).labels)
        self.assertEqual(app.forge.queued(), [])

    def test_a_lane_that_was_sent_back_can_be_fixed_and_land(self):
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "20\n"})
        queue = self.queue(app)
        while queue.step():
            pass
        self.deliver("A", {"facts/a.txt": "2\n"})
        self.assertNotIn(pulls.BOUNCED, app.forge.get(1).labels)
        while queue.step():
            pass
        self.assertEqual((self.state("A"), app.forge.get(1).state), (lanes.DONE, "merged"))

    def test_a_batch_holds_no_more_than_the_limit(self):
        self.plan(*"ABCD", cap=4)
        for lane in "ABCD":
            app = self.deliver(lane, {f"facts/{lane}.txt": "1\n"})
        queue = self.queue(app)
        queue.step()
        self.assertEqual(queue.current().numbers, "#1 #2 #3")


class CleaningUp(ProjectTest):
    def setUp(self):
        super().setUp()
        self.plan("A")
        self.lane = self.deliver("A", {"facts/a.txt": "3\n"})
        self.run_queue(self.queue(self.lane))

    def test_commits_that_have_not_landed_are_kept(self):
        """Also when something else is checked out in the worktree."""
        self.write(self.lane, "A", {"later.txt": "x"})
        git("checkout", "--quiet", "--detach", "HEAD~1", cwd=self.lane.repo.worktree("A"))
        self.assertEqual(orchestrator.cleanup(self.lane), ["A: kept, because it has commits that are not on the main branch"])
        self.assertTrue(self.lane.repo.rev("refs/heads/lane/A"))

    def test_a_worktree_of_yours_in_the_same_folder(self):
        mine = self.lane.cfg.worktrees / "mine"
        git("worktree", "add", "--quiet", "-b", "an-idea", str(mine), cwd=self.root)
        self.assertEqual(orchestrator.cleanup(self.lane, ["mine"]), ["mine: kept, because it is not the worktree of a lane"])
        self.assertEqual(orchestrator.cleanup(self.lane), ["A: worktree and branch removed"])
        self.assertTrue(mine.exists())


class Conflicts(ProjectTest):
    def test_a_conflict_with_main_goes_back_with_the_file_names(self):
        self.plan("A")
        app = self.deliver("A", {"shared.txt": "from A\n"})
        (self.root / "shared.txt").write_text("from main\n", encoding="utf-8")
        git("commit", "--quiet", "-am", "someone else", cwd=self.root)
        self.assertFalse(self.queue(app).step())
        self.assertIn("conflicts with main in shared.txt", self.row("A")["reason"])

    def test_a_conflict_with_one_ahead_waits_for_that_one(self):
        self.plan("A", "B")
        self.deliver("A", {"shared.txt": "from A\n"})
        app = self.deliver("B", {"shared.txt": "from B\n"})
        queue = self.queue(app)
        queue.step()
        self.assertEqual((queue.current().numbers, self.state("B")), ("#1", lanes.QUEUED))
        while queue.step():
            pass
        self.assertEqual((self.state("A"), self.state("B")), (lanes.DONE, lanes.RESUME))


class Surprises(ProjectTest):
    def test_main_moved_during_the_test(self):
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        queue = self.queue(app)
        queue.step()
        old = queue.current().head
        git("commit", "--quiet", "--allow-empty", "-m", "a hotfix", cwd=self.root)
        self.assertTrue(queue.step())  # dropped
        self.assertEqual(self.state("A"), lanes.QUEUED)
        queue.step()
        self.assertNotEqual(queue.current().head, old)
        queue.step()
        self.assertEqual(self.state("A"), lanes.DONE)

    def test_a_pull_request_that_changed_during_the_test_does_not_land_untested(self):
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        queue = self.queue(app)
        queue.step()
        self.write(app, "A", {"facts/a.txt": "2\n"})  # nobody has tested, read or approved this one
        self.run_queue(queue)
        self.assertNotIn("facts/a.txt", self.on_main())
        self.assertEqual(self.state("A"), lanes.RESUME)
        self.assertIn("was added to it after it was queued", self.row("A")["reason"])

    def test_a_commit_that_came_while_it_was_queued_does_not_land_either(self):
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        self.write(app, "A", {"facts/a.txt": "2\n"})
        self.run_queue(self.queue(app))
        self.assertEqual((self.state("A"), "facts/a.txt" in self.on_main()), (lanes.RESUME, False))

    def test_a_step_that_died_after_the_landing_is_finished_by_the_next_one(self):
        self.plan("A", "B")
        self.deliver("A", {"facts/a.txt": "3\n"})
        app = self.deliver("B", {"facts/b.txt": "4\n"})
        queue, told = self.queue(app), []

        def comment(number, text):
            told.append(number)
            if len(told) == 2:
                raise OSError("the network is gone")

        app.forge.comment = comment
        queue.step()
        with self.assertRaises(OSError):
            queue.step()
        self.assertEqual((self.state("A"), self.state("B")), (lanes.DONE, lanes.DONE))  # GitHub is told last
        self.assertEqual(queue.current().numbers, "#1 #2")
        queue.step()
        self.assertEqual((queue.current(), told), (None, [1, 2, 2]))  # A was not told twice

    def test_a_main_branch_that_refuses_the_commit_pauses_the_queue_and_keeps_the_result(self):
        self.plan("A")
        app = self.deliver("A", {"shared.txt": "from A\n"})
        (self.root / "shared.txt").write_text("work in progress\n", encoding="utf-8")  # in the checkout of main
        queue = self.queue(app)
        queue.step()
        for _ in range(2):
            with self.assertRaisesRegex(LaneError, "the next step tries again"):
                queue.step()
        self.assertFalse(queue.step())
        self.assertIn("does not accept the tested commit", app.store.get("queue_paused"))
        git("checkout", "--quiet", "shared.txt", cwd=self.root)
        queue.resume()
        queue.step()
        self.assertEqual(self.state("A"), lanes.DONE)

    def test_someone_takes_a_pull_request_out_of_the_queue(self):
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        app.forge.label(1, remove=("queue",))
        self.queue(app).step()
        self.assertEqual(self.state("A"), lanes.PAUSED)
        self.assertIn("A is paused: pull request #1 was taken out of the queue", inbox.pending(app.store)[-1]["text"])

    def test_a_branch_that_is_gone_does_not_block_the_others(self):
        self.plan("A", "B")
        self.deliver("A", {"facts/a.txt": "3\n"})
        app = self.deliver("B", {"facts/b.txt": "4\n"})
        app.repo.git("worktree", "remove", "--force", str(app.repo.worktree("A")))
        app.repo.git("branch", "-D", "lane/A")
        queue = self.queue(app)
        while queue.step():
            pass
        self.assertEqual((self.state("A"), self.state("B")), (lanes.RESUME, lanes.DONE))

    def test_a_branch_with_another_history_does_not_block_the_others(self):
        self.plan("A", "B")
        self.deliver("A", {"facts/a.txt": "3\n"})
        app = self.deliver("B", {"facts/b.txt": "4\n"})
        foreign = git("commit-tree", "main^{tree}", "-m", "no parent", cwd=self.root).strip()
        git("update-ref", "refs/heads/lane/A", foreign, cwd=self.root)
        app.store.run("UPDATE queued SET head = ? WHERE number = 1", foreign)
        self.run_queue(self.queue(app))
        self.assertEqual((self.state("A"), self.state("B")), (lanes.RESUME, lanes.DONE))
        self.assertIn("no commit in common with main", self.row("A")["reason"])


class Blame(ProjectTest):
    """Before a pull request is sent back, the queue makes sure that it is the one at fault."""

    def test_checks_that_were_cancelled_once_are_repeated(self):
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        queue = self.queue(app)
        queue.step()
        self.verdicts[queue.current().head] = Verdict("lost", "cancelled")
        self.assertTrue(queue.step())
        self.assertEqual((queue.current(), self.state("A")), (None, lanes.QUEUED))
        self.verdicts.clear()  # a new batch within the same second is the same commit
        self.run_queue(queue)
        self.assertEqual(self.state("A"), lanes.DONE)

    def test_a_test_that_hangs_until_the_time_limit(self):
        """GitHub reports that as cancelled too, every time."""
        self.plan("A", "B")
        self.deliver("A", {"facts/a.txt": "3\n"})
        app = self.deliver("B", {"facts/b.txt": "4\n"})
        queue, checks = self.queue(app), app.forge.checks

        def hangs_with_b(commit):
            files = git("ls-tree", "-r", "--name-only", commit, cwd=self.root)
            return Verdict("lost", "cancelled") if "facts/b.txt" in files else checks(commit)

        app.forge.checks = hangs_with_b
        self.run_queue(queue)
        self.assertEqual((self.state("A"), self.state("B")), (lanes.DONE, lanes.RESUME))
        self.assertIn("cancelled 3 times in a row. Does something in it hang until the time limit?", self.row("B")["reason"])

    def test_cancelled_tests_of_another_pull_request_do_not_count(self):
        self.plan("A", "B")
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        queue, checks = self.queue(app), app.forge.checks
        app.forge.checks = lambda commit: Verdict("lost", "cancelled")
        for _ in range(4):  # tested and cancelled, twice
            queue.step()
        queue.bounce(1, "a person has seen that it hangs")
        self.deliver("B", {"facts/b.txt": "4\n"})
        queue.step()
        self.assertEqual(queue.current().numbers, "#2")
        queue.step()
        self.assertEqual((queue.current(), self.state("B")), (None, lanes.QUEUED))
        app.forge.checks = checks
        self.run_queue(queue)
        self.assertEqual(self.state("B"), lanes.DONE)

    def test_a_local_test_that_died_does_not_start_again_while_main_is_tested(self):
        """Only one can run at a time, so each of the two would stop the other one for ever."""
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        queue, started = MergeQueue(app.cfg, app.store, app.repo, app.forge), []

        def start(cfg, store, commit):  # a process that dies at once
            store.set("queue_check", {"commit": commit, "at": store.now()})
            started.append(commit)

        with mock.patch.object(jobs, "start_queue_check", start):
            while not (queue.current() and queue.current().probe):
                self.clock.forward(minutes=2)
                queue.step()
            probe = queue.current().probe
            for _ in range(3):
                queue.step()
        self.assertEqual((started[-1], started.count(probe)), (probe, 1))
        jobs.keep_receipt(app.store, "queue", probe, "tree", True, {"log": "1"})
        queue.step()
        self.assertIn("cancelled 3 times in a row", self.row("A")["reason"])

    def test_ci_that_breaks_while_the_queue_runs(self):
        """That main has passed once answers for one pull request. It is tested again before the next one is blamed."""
        self.plan("A", "B")
        self.deliver("A", {"facts/a.txt": "20\n"})
        app = self.deliver("B", {"facts/b.txt": "4\n"})
        app.cfg.queue.max_batch = 1
        queue = self.queue(app)
        queue.step()
        queue.step()
        self.assertEqual(self.state("A"), lanes.RESUME)
        app.forge.checks = lambda commit: Verdict("red", "no space left")
        self.run_queue(queue)
        self.assertEqual(self.state("B"), lanes.QUEUED)
        self.assertIn("main does not pass its own checks (no space left)", app.store.get("queue_paused"))

    def with_a_red_main(self):
        self.plan("A", "B", "FIX")
        self.deliver("A", {"facts/a.txt": "1\n"})
        app = self.deliver("B", {"facts/b.txt": "1\n"})
        (self.root / "facts" / "base.txt").write_text("11\n", encoding="utf-8")
        git("commit", "--quiet", "-am", "someone else", cwd=self.root)
        queue = self.queue(app)
        self.run_queue(queue)
        self.assertEqual((self.state("A"), self.state("B")), (lanes.QUEUED, lanes.QUEUED))
        return app, queue

    def test_a_red_main_branch_pauses_the_queue_and_that_is_not_forgotten(self):
        app, queue = self.with_a_red_main()
        text = self.events()[-1]
        self.assertIn("The merge queue is paused: main does not pass its own checks (the check)", text)
        self.assertIn("lane mq first <number>", text)
        app.store.run("UPDATE events SET done = ?", self.clock())  # it was handled, but the queue still stands
        queue.step()
        self.assertEqual(self.events(), [])
        self.clock.forward(minutes=61)
        queue.step()
        self.assertEqual(self.events(), [text])
        orchestrator.close(app, force=True)
        self.plan("A")
        self.assertEqual(self.events(), [])
        queue.step()
        self.assertEqual(self.events(), [text])  # main is still broken, and the next batch cannot land either

    def test_a_pause_and_its_event_come_together(self):
        app, queue = self.with_a_red_main()
        queue.resume()
        with mock.patch.object(inbox, "raise_event", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.run_queue(queue)
        self.assertIsNone(app.store.get("queue_paused"))
        self.run_queue(queue)
        self.assertEqual((len(self.events()), bool(app.store.get("queue_paused"))), (1, True))

    def test_the_pull_request_that_repairs_main_goes_first(self):
        app, queue = self.with_a_red_main()
        self.deliver("FIX", {"facts/base.txt": "2\n"})
        with self.assertRaisesRegex(LaneError, "#7 is not queued"):
            queue.put_first(7)
        queue.put_first(3)
        queue.resume()
        queue.step()
        self.assertEqual(queue.current().numbers, "#3")
        self.run_queue(queue)
        self.assertEqual([self.state(lane) for lane in ("A", "B", "FIX")], [lanes.DONE] * 3)


class WithRemote(ProjectTest):
    remote = True

    def test_at_the_end_people_hear_how_to_get_the_work(self):
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        self.run_queue(self.queue(app))
        text = orchestrator.close(self.app("boss"))
        self.assertIn("main on this computer is 2 commits behind origin. To get what has landed, on main: git pull", text)

    def test_it_lands_on_the_remote(self):
        self.assertIn("is pushed to main on origin", orchestrator.start(self.plan("A", start=False)))
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        self.assertIn("lane/A", git("branch", "--list", "--format=%(refname:short)", cwd=self.bare))
        queue = self.queue(app)
        while queue.step():
            pass
        self.assertIn("facts/a.txt", self.on_main())
        self.assertEqual(self.state("A"), lanes.DONE)

    def test_someone_pushed_to_main_at_the_last_moment(self):
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        queue = self.queue(app)
        queue.step()
        other = self.root.parent / "other"
        git("clone", "--quiet", str(self.bare), str(other), cwd=self.root.parent)
        git("-c", "user.name=O", "-c", "user.email=o@example.invalid", "commit", "-q", "--allow-empty", "-m", "x", cwd=other)
        fetch = app.repo.fetch
        app.repo.fetch = lambda: None  # the queue has not seen it yet
        git("push", "--quiet", "origin", "main", cwd=other)
        app.repo.land, land = (lambda *words: (setattr(app.repo, "fetch", fetch), land(*words))[1]), app.repo.land
        self.assertTrue(queue.step())
        self.assertEqual((self.state("A"), app.store.get("queue_paused")), (lanes.QUEUED, None))
        while queue.step():
            pass
        self.assertEqual(self.state("A"), lanes.DONE)

    def test_a_commit_that_someone_took_off_main_does_not_come_back(self):
        git("commit", "--quiet", "--allow-empty", "-m", "a password by mistake", cwd=self.root)
        git("push", "--quiet", "origin", "main", cwd=self.root)
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        queue = self.queue(app)
        queue.step()
        land = app.repo.land

        def at_the_same_moment(commit, base):
            git("push", "--quiet", "--force", "origin", "main~1:main", cwd=self.root)
            return land(commit, base)

        app.repo.land = at_the_same_moment
        self.assertTrue(queue.step())
        app.repo.land = land
        self.run_queue(queue)  # the branch of the lane has it too, because it began there
        self.assertEqual((self.state("A"), self.on_main() & {"facts/a.txt"}), (lanes.RESUME, set()))
        commit, reason = git("rev-parse", "main", cwd=self.root)[:10], self.row("A")["reason"]
        self.assertIn(f"it contains {commit}, which somebody took off main", reason)
        self.assertIn(f"git rebase --onto origin/main {commit}", reason)

        app, held = self.take("A")
        git("rebase", "--quiet", "--onto", "origin/main", commit, cwd=app.repo.worktree("A"))
        self.mark_tested(app, "A")
        pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, held)
        pulls.queue(app.cfg, app.store, app.repo, app.forge, held)
        self.run_queue(self.queue(app))
        self.assertEqual(self.state("A"), lanes.DONE)
        self.assertNotIn("password", git("log", "--format=%s", "main", cwd=self.bare))

    def test_a_push_that_worked_but_was_reported_as_failed(self):
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        queue = self.queue(app)
        queue.step()
        land = app.repo.land
        app.repo.land = lambda commit, base: land(commit, base) or "the connection was reset"
        self.assertTrue(queue.step())
        self.assertEqual((self.state("A"), app.store.get("queue_paused")), (lanes.DONE, None))

    def test_a_push_that_fails_for_a_moment_is_repeated(self):
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        queue = self.queue(app)
        queue.step()
        land, app.repo.land = app.repo.land, lambda commit, base: "Could not resolve host"
        with self.assertRaisesRegex(LaneError, "the next step tries again: Could not resolve host"):
            queue.step()
        app.repo.land = land
        self.assertTrue(queue.step())
        self.assertEqual((self.state("A"), app.store.get("queue_paused")), (lanes.DONE, None))

    def test_the_rebased_branch_of_a_lane_never_replaces_a_commit_of_someone_else(self):
        self.plan("A")
        app, held = self.take("A")
        self.write(app, "A", {"facts/a.txt": "3\n"})
        pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, held, "Work of A", BODY)
        other = self.root.parent / "other"
        git("clone", "--quiet", "--branch", "lane/A", str(self.bare), str(other), cwd=self.root.parent)
        git("-c", "user.name=O", "-c", "user.email=o@example.invalid", "commit", "-q", "--allow-empty", "-m", "a correction", cwd=other)
        git("push", "--quiet", "origin", "lane/A", cwd=other)
        self.write(app, "A", {"facts/a.txt": "4\n"})
        for _ in range(2):  # also when its session has fetched meanwhile, and so has seen the commit
            with self.assertRaisesRegex(LaneError, "lane/A on origin has commits that yours does not have"):
                pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, held)
            git("fetch", "--quiet", "origin", cwd=self.root)
        git("merge", "--quiet", "--no-edit", "origin/lane/A", cwd=app.repo.worktree("A"))
        pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, held)
        self.assertIn("a correction", git("log", "--format=%s", "lane/A", cwd=self.bare))


class Trial(ProjectTest):
    """Settings with which somebody can try it: nothing is pushed, and their own main branch stays where it is."""

    remote = True
    settings = '[project]\nmain = "trial"\nremote = ""\n'

    def test_nothing_leaves_this_computer(self):
        git("branch", "--no-track", "trial", "main", cwd=self.root)
        there = git("for-each-ref", cwd=self.bare)
        here = git("rev-parse", "main", cwd=self.root)
        self.assertIn("nothing is pushed", orchestrator.start(self.plan("A", start=False)))
        app = self.deliver("A", {"facts/a.txt": "3\n"})
        self.run_queue(self.queue(app))
        self.assertEqual(self.state("A"), lanes.DONE)
        self.assertIn("facts/a.txt", git("ls-tree", "-r", "--name-only", "trial", cwd=self.root))
        self.assertEqual((git("for-each-ref", cwd=self.bare), git("rev-parse", "main", cwd=self.root)), (there, here))


class MergedByHand(ProjectTest):
    def merge(self, *how):
        git("merge", "--quiet", *how, "lane/A", cwd=self.root)
        return git("rev-parse", "HEAD", cwd=self.root).strip()

    def test_the_lane_of_a_queued_branch_is_finished(self):
        self.plan("A", "B")
        self.deliver("A", {"facts/a.txt": "3\n"})
        commit = self.merge("--no-ff", "-m", "by hand")
        app = self.deliver("B", {"facts/b.txt": "4\n"})
        self.run_queue(self.queue(app))
        self.assertEqual((self.state("A"), self.row("A")["landed"], self.state("B")), (lanes.DONE, commit, lanes.DONE))

    def test_a_session_that_still_works_on_it_is_told_and_can_finish(self):
        self.plan("A")
        app, held = self.take("A", "s1")
        self.write(app, "A", {"facts/a.txt": "3\n"})
        pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, held, "Work of A", BODY)
        commit = self.merge("--ff-only")
        for _ in range(2):
            self.queue(app).step()
            self.clock.forward(minutes=3)
        (message,) = inbox.take_messages(app.store, "A")
        self.assertIn(f"Pull request #1 is on main already, as {commit[:10]}", message)
        self.assertIn("pull request #1 is on main already", worker.next_step(app))
        with self.assertRaisesRegex(LaneError, "`lane queue` finishes the lane"):
            pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, held)
        self.assertEqual(pulls.queue(app.cfg, app.store, app.repo, app.forge, held).state, "merged")
        self.assertEqual((self.state("A"), self.row("A")["landed"]), (lanes.DONE, commit))

    def test_what_is_left_over_goes_into_a_second_pull_request(self):
        self.plan("A")
        app, held = self.take("A", "s1")
        self.write(app, "A", {"facts/a.txt": "3\n"})
        pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, held, "Work of A", BODY)
        self.merge("--no-ff", "-m", "by hand")
        self.queue(app).step()
        self.write(app, "A", {"facts/a.txt": "4\n"})
        self.mark_tested(app, "A")
        with self.assertRaisesRegex(LaneError, "merged already, but without all of your work"):
            pulls.queue(app.cfg, app.store, app.repo, app.forge, held)
        change = pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, held, "The rest of A", BODY)
        self.assertEqual((change.number, self.row("A")["landed"]), (2, ""))
        pulls.queue(app.cfg, app.store, app.repo, app.forge, held)
        self.run_queue(self.queue(app))
        self.assertEqual((self.state("A"), app.forge.get(2).state), (lanes.DONE, "merged"))


class PeopleMerge(ProjectTest):
    """Manual mode, on the local list of pull requests in the place of GitHub's."""

    mode = "local"

    def setUp(self):
        super().setUp()
        self.plan("A")
        self.deliverer = self.deliver("A", {"facts/a.txt": "3\n"})
        self.deliverer.cfg.queue.mode = "manual"

    def follow(self):
        self.clock.forward(minutes=5)
        self.assertFalse(self.queue(self.deliverer).step())

    def test_a_merge_by_hand_finishes_the_lane(self):
        self.follow()
        self.assertEqual(self.state("A"), lanes.QUEUED)
        git("merge", "--quiet", "lane/A", cwd=self.root)
        self.follow()
        self.assertEqual(self.state("A"), lanes.DONE)

    def test_closing_it_pauses_the_lane(self):
        self.deliverer.forge.close(1)
        self.follow()
        self.assertEqual((self.state("A"), self.row("A")["reason"]), (lanes.PAUSED, "pull request #1 was closed without merging"))

    def test_a_reviewer_or_red_checks_send_it_back(self):
        self.deliverer.forge.changes_requested = lambda number, head: True
        self.follow()
        self.assertEqual(self.state("A"), lanes.RESUME)
        self.assertIn("a reviewer asked for changes", self.row("A")["reason"])


class Body(unittest.TestCase):
    def test_the_words_used_in_these_tests_are_complete(self):
        self.assertTrue(pulls.text_under(BODY, "Evidence:") and pulls.text_under(BODY, "Noticed:"))


if __name__ == "__main__":
    unittest.main()
