"""A worker's way from waiting to the queue, and everything that keeps an unfinished lane out of it."""

import threading
import time
import unittest
from unittest import mock

from lanecrew import inbox, integrity, jobs, lanes, orchestrator, pulls, worker
from lanecrew.app import App
from lanecrew.errors import NOTHING_YET, LaneError

from support import BODY, ProjectTest, git


class Waiting(ProjectTest):
    def setUp(self):
        super().setUp()
        before, worker.POLL_SECONDS = worker.POLL_SECONDS, 0.05
        self.addCleanup(setattr, worker, "POLL_SECONDS", before)

    def test_a_wait_ends_with_an_offer_and_the_claim_says_everything(self):
        self.plan({"id": "A", "title": "Count the facts", "owns": ["facts/**"]})
        app = self.app("s1")
        app.cfg.path("briefs", "COMMON.md").write_text("Always be kind.", encoding="utf-8")
        (self.root / "lanecrew-rules.md").write_text("Amounts are whole cents.", encoding="utf-8")
        inbox.tell(app.store, "A", "start small")
        code, text = worker.wait(app)
        self.assertEqual(code, 0)
        self.assertIn("A is offered to this session. Run `lane claim` now", text)
        self.assertIn("`lane claim`", worker.next_step(app))
        text = worker.claim(app)
        for words in ("You hold A now (new work): Count the facts", "facts/**", "start small", "Always be kind.", "- It works."):
            self.assertIn(words, text)
        self.assertLess(text.index("Amounts are whole cents."), text.index("- It works."))
        self.assertTrue((app.repo.worktree("A") / "check.py").exists())

    def test_a_wait_with_a_limit(self):
        self.plan({"id": "A", "deps": ["B"]}, {"id": "B", "model": "opus"})
        code, text = worker.wait(self.app("s1"), model="haiku", minutes=0.002)
        standing = "0 of 2 lanes landed. A: after B. B: needs a session (opus)."
        self.assertEqual((code, text), (NOTHING_YET, f"Nothing yet. {standing} Run `lane work --for 0.002` again."))
        self.assertEqual(self.app().store.all("SELECT * FROM workers"), [])

    def test_a_session_says_only_once_what_it_is_and_how_it_waits(self):
        self.plan({"id": "A", "model": "opus"}, "B")
        app = self.deliver("B", {"facts/b.txt": "3\n"}, session="s1")
        self.assertIn("Start `lane work` in the background", worker.next_step(app))
        self.assertEqual(worker.wait(app, model="haiku", minutes=0.002)[0], NOTHING_YET)
        self.assertIn("Run `lane work --for 0.002`", worker.next_step(app))
        lanes.landed(app.store, "B", "abcdef0123456789", "pull request #1")
        self.assertIn("Otherwise: Run `lane work --for 0.002` again", worker.wait(app, minutes=0.002)[1])
        self.assertEqual(worker.wait(app, minutes=0.002)[0], NOTHING_YET)  # A is not for a haiku

    def test_a_newer_wait_of_the_same_session_ends_the_older_one(self):
        self.plan({"id": "A", "model": "opus"})
        answers = []

        def older():
            app = App(self.root, "s1", self.clock)  # a database connection belongs to the thread that opened it
            answers.append(worker.wait(app, model="haiku"))
            app.store.close()

        thread = threading.Thread(target=older)
        thread.start()
        while not self.app().store.all("SELECT * FROM workers"):
            time.sleep(0.05)
        worker.wait(self.app("s1"), model="haiku", minutes=0.005)
        thread.join(10)
        self.assertIn("A newer `lane work` of this session waits now", answers[0][1])

    def test_after_the_queue_it_waits_for_its_own_lane_and_then_for_any(self):
        boss = self.plan("A", "B", cap=1)
        app = self.deliver("A", {"facts/a.txt": "3\n"}, session="s1")
        lanes.abandon(boss.store, self.offered_to("other", boss), "make room")  # B is free, but s1 waits for A
        app.store.run("UPDATE lanes SET hold = 'later' WHERE id = 'B'")
        self.assertEqual(worker.own_lane(app), "A")
        self.assertIn("A is queued", worker.next_step(app))
        lanes.landed(app.store, "A", "abcdef0123456789", "pull request #1")
        self.assertIn("A landed as abcdef0123", worker.wait(app)[1])
        self.assertEqual(worker.own_lane(app), "")
        self.assertEqual(worker.wait(app, minutes=0.002)[0], NOTHING_YET)

    def once_it_waits(self, do):
        """Let another process, played by a thread, do something as soon as a session waits."""

        def play():
            app = App(self.root, "boss", self.clock)
            while not app.store.all("SELECT * FROM workers"):
                time.sleep(0.02)
            do(app)
            app.store.close()

        thread = threading.Thread(target=play)
        thread.start()
        self.addCleanup(thread.join, 30)

    def offered_to(self, session, boss):
        lanes.register(boss.store, session)
        return boss.advance().release[0][0]

    def test_closing_the_batch_ends_the_wait(self):
        self.plan({"id": "A", "model": "opus"})
        self.once_it_waits(lambda app: orchestrator.close(app, "", force=True))
        self.assertIn("The batch is closed", worker.wait(self.app("s1"), model="haiku", minutes=1)[1])
        self.assertIn("If you worked on the last one, you are finished", worker.next_step(self.app("s1")))
        self.assertIn("Nothing yet. No batch is running.", worker.wait(self.app("s1"), minutes=0.002)[1])

    def test_an_offer_that_was_taken_back_unseen(self):
        """The computer slept: when it wakes up, the conductor may be quicker than the wait."""
        self.plan({"id": "A", "model": "opus"})
        self.once_it_waits(lambda app: app.store.run("DELETE FROM workers"))
        self.assertEqual(worker.wait(self.app("s1"), model="haiku", minutes=0.08)[0], NOTHING_YET)

    def test_an_offer_in_the_last_moment_is_not_lost(self):
        self.plan({"id": "A", "model": "opus"})
        app = self.app("s1")
        token = lanes.register(app.store, "s1")
        app.advance()  # A goes to s1
        self.assertFalse(lanes.stop_waiting(app.store, "s1", token))
        self.assertIn("A is offered to this session", worker.wait(app, minutes=0.002)[1])

    def test_it_belongs_in_a_session(self):
        self.plan("A")
        with self.assertRaisesRegex(LaneError, "inside one"):
            worker.wait(self.app(""))


class NextStep(ProjectTest):
    def test_it_follows_the_work(self):
        self.plan("A")
        app, held = self.take("A", "s1")
        folder = app.repo.worktree("A")
        self.assertIn("nothing is committed yet", worker.next_step(app))
        (folder / "new.txt").write_text("x", encoding="utf-8")
        self.assertIn("1 file not committed yet", worker.next_step(app))
        self.write(app, "A", {"facts/a.txt": "30\n"})
        self.assertIn("run `lane gate`", worker.next_step(app))
        result = jobs.gate(app.cfg, app.store, app.repo, held, "s1")
        self.assertEqual((result.code, result.tail), (1, "total is 31"))
        self.assertIn("the gate failed", worker.next_step(app))
        self.write(app, "A", {"facts/a.txt": "3\n"})
        self.assertEqual(jobs.gate(app.cfg, app.store, app.repo, held, "s1").code, 0)
        self.assertIn("`lane pr`", worker.next_step(app))
        pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, held, "Facts", BODY)
        self.assertIn("then `lane queue`", worker.next_step(app))

    def test_a_lane_that_came_back_from_the_queue(self):
        self.plan("A")
        app = self.deliver("A", {"facts/a.txt": "3\n"}, session="s1")
        self.queue(app).bounce(1, "the checks failed: test")
        why = "the queue sent pull request #1 back: the checks failed: test"
        self.assertIn(why, worker.wait(app)[1])
        lanes.abandon(app.store, "A", "no sign of life")  # the next session still has to know what is wrong
        app, held = self.take("A", "s2")
        for text in (worker.briefing(app, held, False), worker.next_step(app)):
            self.assertIn(f"the last session was given up on: no sign of life; before that: {why}", text)
            self.assertIn("git merge main", text)
        self.assertNotIn("the gate passed", worker.next_step(app))
        self.write(app, "A", {"facts/a.txt": "4\n"})
        self.assertIn("run `lane gate`", worker.next_step(app))
        self.assertNotIn("git merge", worker.briefing(app, held, False))

    def test_a_handover_needs_notes_from_this_session(self):
        self.plan("A")
        app, held = self.take("A", "s1")
        notes = app.notes_path("A")
        with self.assertRaisesRegex(LaneError, "Write your notes first"):
            worker.hand_over(app, held, "context is full")
        notes.parent.mkdir(exist_ok=True)
        notes.write_text("Half done.", encoding="utf-8")
        worker.hand_over(app, held, "context is full")
        self.assertEqual(self.state("A"), lanes.HANDOVER)
        self.assertIn("has ended", worker.next_step(app))
        fresh, held = self.take("A", "s2")
        text = worker.briefing(fresh, held, False)
        self.assertIn("Why it needs a session: context is full", text)
        self.assertIn(notes.as_posix(), text)

    def test_a_question_that_stops_the_lane(self):
        self.plan("A", "B", cap=1)
        app, _ = self.take("A", "s1")
        text = worker.ask(app, "", "Blue or green?", ["blue", "green"], "blue", "the header", pause=True)
        self.assertIn("A is paused", text)
        self.assertEqual((self.state("A"), worker.own_lane(app)), (lanes.PAUSED, "A"))

    def test_stopping_for_a_question_that_was_sent_before(self):
        self.plan("A")
        app, held = self.take("A", "s1")
        self.assertIn("`lane next` shows it", worker.ask(app, "A", "Blue?", [], "", "", pause=False))
        self.assertIn("it ends when question 1 is answered", worker.pause(app, held, "nothing else is left"))
        self.assertIn("goes on now", inbox.answer(app.store, 1, "yes"))
        self.assertEqual(self.state("A"), lanes.RESUME)

        app, held = self.take("A", "s1")
        self.assertIn("it ends when A goes on", worker.pause(app, held, "the printer is broken"))
        self.assertIn('lane resume A "<how>"', inbox.pending(app.store)[-1]["text"])

    def test_an_answer_in_the_moment_when_the_lane_stops(self):
        """It would wait for that answer for ever, and nobody would hear of it."""
        boss = self.plan("A")
        app, held = self.take("A", "s1")
        inbox.ask(boss.store, "A", "Blue?", [], "", "")
        begin = app.store.tx

        def tx():
            if inbox.open_questions(boss.store):
                inbox.answer(boss.store, 1, "yes")
            return begin()

        with mock.patch.object(app.store, "tx", tx):
            worker.pause(app, held, "nothing else is left")
        self.assertIn('lane resume A "<how>"', inbox.pending(boss.store)[-1]["text"])


class Ready(ProjectTest):
    """`problems`: what keeps a pull request out of the queue."""

    def ready(self, files, body=BODY, tested=True):
        """The problems of a lane that made this change."""
        self.plan("A")
        self.work, self.held = self.take("A", "s1")
        self.write(self.work, "A", files)
        if tested:
            self.mark_tested(self.work, "A")
        return self.again(body)

    def again(self, body=BODY):
        app = self.work
        change = pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, self.held, "Title", body)
        return pulls.problems(app.cfg, app.store, app.repo, app.forge.get(change.number), self.held)

    def reviewed(self, commit="HEAD", by="reviewer", findings=0, fixed=0):
        pulls.record_review(self.work.store, self.work.repo, self.held, commit, by, findings, fixed, "")

    def test_a_finished_lane_has_none(self):
        self.assertEqual(self.ready({"facts/a.txt": "3\n"}), [])

    def test_everything_that_is_missing_is_listed_at_once(self):
        self.ready({"shared.txt": "from A\n"}, tested=False)
        (self.root / "shared.txt").write_text("from main\n", encoding="utf-8")
        git("commit", "--quiet", "-am", "someone else", cwd=self.root)
        (self.work.repo.worktree("A") / "left.txt").write_text("x", encoding="utf-8")
        with self.assertRaises(LaneError) as caught:
            pulls.queue(self.work.cfg, self.work.store, self.work.repo, self.work.forge, self.held)
        text = str(caught.exception)
        for words in ("1 file not committed: left.txt", "the gate has not run", "conflicts with main in shared.txt"):
            self.assertIn(words, text)
        self.assertEqual(self.state("A"), lanes.WORKING)

    def test_a_red_gate_is_not_enough(self):
        self.ready({"facts/a.txt": "3\n"}, tested=False)
        self.mark_tested(self.work, "A", ok=False)
        self.assertIn("the gate failed on your last commit: gate.log", self.again()[0])

    def test_a_large_change_needs_a_review_and_keeps_it_through_small_repairs(self):
        big = {"big.py": "".join(f"line_{number} = {number}\n" for number in range(450))}
        self.assertIn("it changes 450 lines", self.ready(big)[0])
        with self.assertRaisesRegex(LaneError, "say why with --notes"):
            self.reviewed(findings=2, fixed=1)
        with self.assertRaisesRegex(LaneError, "There is no commit 1234567 here. Which one did reviewer read"):
            self.reviewed("1234567")
        self.reviewed(findings=2, fixed=2)
        self.assertEqual(self.again(), [])
        self.write(self.work, "A", {"small.py": "x = 1\n" * 5})
        self.mark_tested(self.work, "A")
        self.assertEqual(self.again(), [])
        read = self.write(self.work, "A", {"more.py": "y = 1\n" * 60})
        self.mark_tested(self.work, "A")
        self.assertIn("since its review", self.again()[0])
        self.reviewed(read)
        self.assertEqual(self.again(), [])

    def test_a_review_covers_what_was_read_and_not_the_repairs_after_it(self):
        self.ready({"big.py": "".join(f"line_{number} = {number}\n" for number in range(450))})
        read = self.work.repo.rev("lane/A")
        after = self.write(self.work, "A", {"repairs.py": "x = 1\n" * 60})
        self.mark_tested(self.work, "A")
        self.reviewed(read, findings=3, fixed=3)
        self.assertIn("since its review", self.again()[0])
        self.reviewed(after, by="another")
        self.reviewed(read, by="late")  # one that holds is enough, in any order
        self.assertEqual(self.again(), [])
        shown = orchestrator.show(self.app("boss"), "A")
        for words in (f"Reviewed by reviewer at {read[:10]}: 3 findings, 3 fixed", f"Reviewed by another at {after[:10]}: 0 findings"):
            self.assertIn(words, shown)

    def test_every_change_to_a_risky_file_needs_a_review(self):
        self.assertEqual(self.ready({"login/token.py": "minutes = 5\n", "page.py": "a = 1\n"}), [])
        settings = self.work.cfg.pull_request
        settings.review_always, settings.review_above_lines = ["login/**"], 0
        self.assertIn("files that always need a fresh review (login/token.py)", self.again()[0])
        self.reviewed()
        self.assertEqual(self.again(), [])
        self.write(self.work, "A", {"page.py": "a = 2\n"})
        self.mark_tested(self.work, "A")
        self.assertEqual(self.again(), [])
        self.write(self.work, "A", {"login/token.py": "minutes = 500\n"})
        self.mark_tested(self.work, "A")
        self.assertIn("login/token.py changed after the review", self.again()[0])

    def test_weaker_checks_have_to_be_explained(self):
        found = self.ready({"tests/test_a.py": "import pytest\n@pytest.mark.skip\ndef test_a():\n    assert True\n"})
        self.assertIn("tests/test_a.py:2: @pytest.mark.skip", found[0])
        self.assertEqual(self.again(BODY + "\nGate integrity: the feature is behind a flag."), [])

    def test_changes_to_the_gate_need_the_orchestrator(self):
        workflow = ".github/workflows/ci.yml"
        with self.assertRaisesRegex(LaneError, f"Not pushed: it changes protected files .{workflow}"):
            self.ready({workflow: "on: push\n"})
        boss = self.app("boss")
        self.assertIn("lane approve A", inbox.pending(boss.store)[-1]["text"])
        pulls.approve(boss.cfg, boss.store, boss.repo, "A", "it only adds a job")
        self.assertIn("are approved", inbox.take_messages(boss.store, "A")[0])
        self.assertEqual(self.again(), [])
        self.write(self.work, "A", {workflow: "on: never\n"})
        self.mark_tested(self.work, "A")
        with self.assertRaisesRegex(LaneError, "protected files"):
            self.again()  # what was approved was the text, not the file


class PullRequests(ProjectTest):
    remote = True

    def test_an_open_one_keeps_its_text_when_only_the_branch_is_pushed(self):
        self.plan("A")
        app, held = self.take("A")
        with self.assertRaisesRegex(LaneError, "no commits of its own"):
            pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, held, "Title", BODY)
        self.write(app, "A", {"a.txt": "1"})
        with self.assertRaisesRegex(LaneError, "Evidence:, Noticed:"):
            pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, held, "Title", "Done.")
        with self.assertRaisesRegex(LaneError, "needs --title and --body-file"):
            pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, held)
        pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, held, "Title", BODY)
        head = self.write(app, "A", {"a.txt": "2"})
        change = pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, held)
        self.assertEqual((change.number, change.title, change.body), (1, "Title", BODY))
        self.assertEqual(git("rev-parse", "lane/A", cwd=self.bare).strip(), head)

    def test_a_workflow_is_not_pushed_before_somebody_has_read_it(self):
        """GitHub would run it at once."""
        boss = self.plan("A")
        app, held = self.take("A")
        self.write(app, "A", {".github/workflows/new.yml": "on: push\n"})
        with self.assertRaisesRegex(LaneError, "Not pushed: it changes protected files"):
            pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, held, "Title", BODY)
        self.assertEqual(git("branch", "--list", "lane/A", cwd=self.bare), "")
        worker.pause(app, held, pulls.WAITS)
        pulls.approve(boss.cfg, boss.store, boss.repo, "A", "it only tests")
        self.assertEqual((self.state("A"), self.events()), (lanes.RESUME, []))  # it does not have to be told twice
        self.assertIn("Run `lane pr` again", self.row("A")["reason"])
        app, held = self.take("A")
        pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, held, "Title", BODY)
        self.assertIn("lane/A", git("branch", "--list", "lane/A", cwd=self.bare))

    def test_a_session_that_loses_its_lane_leaves_the_pull_request_alone(self):
        boss = self.plan("A")
        app, held = self.take("A")
        first = self.write(app, "A", {"a.txt": "1"})
        pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, held, "Title", BODY)
        self.mark_tested(app, "A")
        label = app.forge.label

        def lose(number, add=(), remove=()):
            if add:
                lanes.abandon(boss.store, "A", "no sign of life")
            label(number, add=add, remove=remove)

        with mock.patch.object(app.forge, "label", lose), self.assertRaisesRegex(LaneError, "no longer holds A"):
            pulls.queue(app.cfg, app.store, app.repo, app.forge, held)
        self.write(app, "A", {"a.txt": "2"})
        self.mark_tested(app, "A")
        for step in (pulls.open_pull_request, pulls.queue):
            with self.assertRaises(LaneError):
                step(app.cfg, app.store, app.repo, app.forge, held)
        self.assertEqual(git("rev-parse", "lane/A", cwd=self.bare).strip(), first)
        self.assertEqual((app.forge.get(1).labels, app.store.all("SELECT * FROM queued")), ((), []))
        self.assertEqual(self.state("A"), lanes.HANDOVER)

    def test_files_of_other_lanes_are_found(self):
        app = self.plan({"id": "A", "owns": ["facts/**"]})
        worker_app, _ = self.take("A")
        head = self.write(worker_app, "A", {"facts/a.txt": "1", "docs/x.md": "x"})
        self.assertEqual(pulls.outside_its_files(app.repo, app.plan().lane("A"), head), ["docs/x.md"])


class Labels(unittest.TestCase):
    def test_where_the_text_may_be(self):
        for body, expected in (
            ("Evidence: 12 tests pass", "12 tests pass"),
            ("**Evidence:** 12 tests pass", "12 tests pass"),
            ("## Evidence\n\n12 tests pass\n\n## Noticed\n\na typo", "12 tests pass"),
            ("- Evidence:\n  - 12 tests pass", "- 12 tests pass"),
            (
                "Evidence: two things\n- The export: 12 tests\nThe import: 3 tests",
                "two things\n- The export: 12 tests\nThe import: 3 tests",
            ),
            ("evidence: yes", "yes"),
            ("Evidence:", ""),
            ("Evidence:\n\nNoticed: a typo", ""),
            ("- Evidence:\n- Noticed: a typo", ""),
            ("## Evidence\n\n## Noticed\n\na typo", ""),
            ("There is evidence of a bug", ""),
            ("", ""),
        ):
            self.assertEqual(pulls.text_under(body, "Evidence:"), expected, body)


class Integrity(unittest.TestCase):
    def weakened(self, path, before, after, status="M"):
        lines = [f"--- a/{path}", f"+++ b/{path}", "@@ -1,9 +1,9 @@"]
        lines += [f"-{line}" for line in before] + [f"+{line}" for line in after]
        return integrity.weakened("\n".join(lines), {path: status})

    def test_what_is_reported(self):
        for path, before, after in (
            ("src/a.py", [], ["x = 1  # type: ignore"]),
            ("web/a.test.ts", [], ["it.skip('adds', () => {})"]),
            ("src/lib.rs", [], ["#[ignore]"]),
            ("src/a.ts", [], ["// eslint-disable-next-line"]),
            ("tests/test_a.py", ["    assert a == 1", "    assert b == 2"], ["    assert a == 1"]),
            ("tests/test_a.py", ["    assert a == 1"], ["    # assert a == 1"]),
            ("web/a.test.ts", ["  expect(sum()).toBe(3)"], ["  // expect(sum()).toBe(3)"]),
            ("src/lib.rs", [], ["#[test]", "#[ignore]"]),
            ("tests/test_a.py", [], ["    self.skipTest('later')"]),
            ("tests/test_a.py", [], ["    raise unittest.SkipTest"]),
            ("tests/test_a.py", [], ["    pytest.xfail('later')"]),
            ("web/checks.ts", [], ["describe.only('sums', () => {})"]),
            ("a_test.go", ["    t.Fatal(err)"], []),
        ):
            self.assertTrue(self.weakened(path, before, after), (path, after))

    def test_what_is_not(self):
        for path, before, after in (
            ("tests/test_a.py", ["    assert a == 1"], ["    assert a == 2"]),
            ("src/a.py", ["    assert ready"], []),  # not a test file
            ("README.md", [], ["Use `# noqa` sparingly."]),
            ("src/skip.py", [], ["def skip(self):", "    return self.only"]),
            ("src/pages.rs", [], ["    rows.iter().skip(first).take(20)"]),
            ("tests/test_a.py", ["    # assert the old way"], ["    x = 1"]),
        ):
            self.assertEqual(self.weakened(path, before, after), [], (path, after))

    def test_a_deleted_test_file(self):
        self.assertEqual(self.weakened("tests/test_a.py", ["assert 1"], [], "D"), ["tests/test_a.py: test file deleted"])

    def test_a_deleted_comment_is_not_a_file_name(self):
        diff = "--- a/q.sql\n+++ b/q.sql\n@@ -1,2 +1,2 @@\n--- old words\n-x\n+++ new words\n+y\n"
        found = [(path, sign, number, text) for path, sign, number, text in integrity.changed_lines(diff)]
        old, new = ("q.sql", "-", 1, "-- old words"), ("q.sql", "+", 1, "++ new words")
        self.assertEqual(found, [old, ("q.sql", "-", 2, "x"), new, ("q.sql", "+", 2, "y")])

    def test_globs(self):
        self.assertTrue(integrity.matches(".github/workflows/ci.yml", [".github/workflows/**"]))
        self.assertTrue(integrity.matches("deep/in/package-lock.json", ["*-lock.json"]))
        self.assertFalse(integrity.matches("docs/ci.yml", [".github/workflows/**"]))


class Diffs(ProjectTest):
    def test_the_settings_of_a_person_do_not_change_what_is_read(self):
        self.plan("A")
        app, _ = self.take("A")
        for name, value in (("diff.noprefix", "true"), ("diff.external", "there-is-no-such-tool"), ("color.ui", "always")):
            git("config", name, value, cwd=self.root)
        head = self.write(app, "A", {"docs/größe.txt": "1\n2\n", "facts/base.txt": "2\n"})
        found = integrity.own_lines(app.repo.diff("main", head), ())
        self.assertEqual({path for path, _, _ in found}, {"docs/größe.txt", "facts/base.txt"})
        self.assertEqual(sum(found.values()), 4)


class Receipts(ProjectTest):
    def test_the_gate_tests_a_commit_and_nothing_else(self):
        self.plan("A")
        app, held = self.take("A", "s1")
        (app.repo.worktree("A") / "left.txt").write_text("x", encoding="utf-8")
        with self.assertRaisesRegex(LaneError, "Commit first"):
            jobs.gate(app.cfg, app.store, app.repo, held, "s1")

    def test_a_gate_that_changes_files_gives_no_receipt(self):
        self.plan("A")
        app, held = self.take("A", "s1")
        head = self.write(app, "A", {"check.py": "open('shared.txt', 'w').write('formatted')\n"})
        with self.assertRaisesRegex(LaneError, "tracked files changed while the gate ran"):
            jobs.gate(app.cfg, app.store, app.repo, held, "s1")
        self.assertIsNone(jobs.latest_receipt(app.store, "gate", head))

    def test_a_pass_in_the_worktree_of_a_lane_does_not_count_for_the_queue(self):
        app = self.app()
        head = app.repo.rev("main")
        jobs.keep_receipt(app.store, "gate", head, app.repo.tree(head), True, {"log": "1"})
        with mock.patch.object(jobs, "start_queue_check") as start:
            self.assertEqual(app.forge.checks(head).state, "pending")
        start.assert_called_once_with(app.cfg, app.store, head)
        jobs.keep_receipt(app.store, "queue", head, app.repo.tree(head), False, {"log": "2"})
        verdict = app.forge.checks(head)
        self.assertEqual((verdict.state, verdict.detail), ("red", "the gate command, log 2"))


if __name__ == "__main__":
    unittest.main()
