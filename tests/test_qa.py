"""The independent tester of a lane: what it is given, what it has to show, and what the queue asks for."""

import sys
import unittest
from pathlib import Path
from unittest import mock

from lanecrew import inbox, jobs, lanes, orchestrator, plan, pulls, qa, worker
from lanecrew.errors import LaneError

from support import BODY, ProjectTest, git

BRIEF = """\
# Answer

## Acceptance criteria

- answer.txt says 42
- [ ] nobody has to wait
      longer than a second

  even on Monday

Not part of it: the question.

## Where to look

- facts/
"""
TEST = """\
import pathlib, sys
answer = pathlib.Path("answer.txt")
print("the answer is", answer.read_text() if answer.exists() else "missing")
sys.exit(0 if answer.exists() and answer.read_text() == "42" else 1)
"""
COMMAND = f'"{sys.executable}" tests/answer.py'
PLAN = f"**Command:** `{COMMAND}`\n\n- **Criterion 1:** tests/answer.py\n- Criterion 2: by hand, with a watch\n\nGaps:\n- none\n"
PASSED = "Criterion 1: pass - tests/answer.py\nCriterion 2: **passed** (0.1 s)\nFault: none\nNoticed: nothing\n"


class Tester(ProjectTest):
    """A lane with a tester, whose task is a file that says 42."""

    def setUp(self):
        super().setUp()
        self.plan({"id": "A", "qa": True, "owns": ["facts/**", "tests/**"]})
        self.brief("A", BRIEF)
        self.work, self.held = self.take("A", "s1")
        self.folder = self.work.repo.worktree("A")

    # ---- the steps

    def ask(self, mode, why=""):
        """What the worker hands to a tester, and where the report goes."""
        text = qa.ask(self.work, self.held, mode, why)
        (line,) = [line for line in text.splitlines() if line.startswith("Your report: ")]
        return text, line.removeprefix("Your report: ")

    def report(self, mode, text, why=""):
        _, path = self.ask(mode, why)
        with open(path, "w", encoding="utf-8") as file:
            file.write(text)

    def done(self, because=""):
        return qa.done(self.work, self.held, because)

    def refused(self, because=""):
        with self.assertRaises(LaneError) as caught:
            self.done(because)
        return str(caught.exception)

    def test_a_tester_gets_the_rules_of_the_project(self):
        self.assertNotIn("Rules of this project", self.ask("design")[0])
        (self.root / "lanecrew-rules.md").write_text("- Amounts are whole cents.", encoding="utf-8")
        self.assertIn(f"Rules of this project: {(self.root / 'lanecrew-rules.md').as_posix()}", self.ask("design")[0])

    def design(self, files=None, text=PLAN):
        """A tester's whole first job."""
        self.report("design", text)
        self.write(self.work, "A", files or {"tests/answer.py": TEST}, "tests")
        self.refused()
        return self.done("there is no answer.txt")

    def build(self, answer="42"):
        """The worker's part, up to the gate."""
        self.write(self.work, "A", {"answer.txt": answer, "facts/a.txt": "3\n"})
        self.mark_tested(self.work, "A")

    def on_main(self, files, move=()):
        """Another lane lands meanwhile, and the worker merges the main branch. Returns whether that went without a conflict."""
        for name, text in files.items():
            (self.root / name).parent.mkdir(exist_ok=True)
            (self.root / name).write_text(text, encoding="utf-8", newline="\n")
        if move:
            git("mv", *move, cwd=self.root)
        git("add", ".", cwd=self.root)
        git("commit", "--quiet", "-m", "another lane", cwd=self.root)
        return self.work.repo.attempt("merge", "--quiet", "--no-edit", "main", cwd=self.folder).returncode == 0

    def problem(self):
        head = self.work.repo.rev("HEAD", cwd=self.folder)
        return qa.problem(self.work.cfg, self.work.store, self.work.repo, "A", head)

    # ---- the tests before the code

    def test_the_tester_gets_the_brief_and_not_the_plan_of_the_worker(self):
        text, path = self.ask("design")
        self.assertIn("a new `lanecrew:tester` agent, word for word", text)
        for words in ("Your job this time is design", "briefs/A.md", "facts/**", "\n1. answer.txt says 42\n2. nobody has to wait\n"):
            self.assertIn(words, text)
        self.assertTrue(text.endswith("longer than a second\n  even on Monday"), text)
        self.assertIn("If it is gone, `lane qa design` prints the text for a new one", worker.next_step(self.work))
        first = self.write(self.work, "A", {"tests/half.py": ""}, "half of the tests")
        again, same = self.ask("design")
        self.assertEqual(same, path)
        self.assertIn("A tester before you began this and is gone. See what it left: git log", again)
        self.assertNotIn(first[:10] + "..", again)

    def test_everything_that_a_report_lacks_is_listed_at_once(self):
        self.assertIn("No report is expected now", self.refused())
        self.ask("design")
        self.assertIn("Write your report first", self.refused())
        self.report("design", "Command:\nCriterion 2:\n\nGaps: none\n")
        (self.folder / "left.txt").write_text("x", encoding="utf-8")
        text = self.refused()
        for words in ("not committed: left.txt", "no line `Command:", "for: answer.txt says 42", "for: nobody has to wait"):
            self.assertIn(words, text)
        (self.folder / "left.txt").unlink()
        self.report("design", PLAN)
        self.assertIn("no test is committed yet", self.refused())

    def test_new_tests_are_seen_failing_and_the_tester_says_why(self):
        self.report("design", PLAN)
        self.write(self.work, "A", {"tests/answer.py": TEST})
        text = self.refused("I know it already")  # it has not seen how they fail when they are run here
        self.assertIn("failed with exit code 1", text)
        self.assertIn("the answer is missing", text)
        self.assertIn("lane qa done --because", text)
        self.assertIn("lane qa done --because", self.refused())
        self.assertIn("Accepted: 1 file with tests", self.done("there is no answer.txt"))
        self.assertEqual(qa.last(self.work.store, qa.TESTS, "A")["because"], "there is no answer.txt")
        self.assertIn("No report is expected now", self.refused())

    def test_a_repaired_test_has_to_be_seen_again(self):
        self.report("design", PLAN)
        self.write(self.work, "A", {"tests/answer.py": "import nothing_like_that\n"})
        self.assertIn("nothing_like_that", self.refused())
        self.write(self.work, "A", {"tests/answer.py": TEST})
        self.assertIn("the answer is missing", self.refused("there is no answer.txt"))
        self.done("there is no answer.txt")

    def test_a_test_that_passes_already_proves_nothing(self):
        self.report("design", PLAN)
        self.write(self.work, "A", {"tests/answer.py": TEST, "answer.txt": "42"})
        self.assertIn("these tests pass although the work is not done", self.refused("no reason"))

    def test_when_no_program_can_test_it(self):
        self.report("design", "Command: none, somebody has to look at it\nCriterion 1: by hand\nCriterion 2: by hand\n")
        self.assertIn("Accepted: 0 files", self.done())
        self.build()
        self.report("verify", PASSED)
        self.assertIn("every criterion passes", self.done())
        self.assertEqual(self.problem(), "")

    def test_whose_file_it_is(self):
        self.ask("design")  # this tester is lost, and the worker does not leave the worktree alone
        self.write(self.work, "A", {"facts/impl.txt": "2\n"})
        self.assertTrue(self.on_main({"other/module.py": "", "tests/other.py": ""}))
        self.design()
        self.assertEqual(qa.last(self.work.store, qa.TESTS, "A")["files"], ["tests/answer.py"])

    def test_a_project_that_names_its_tests_in_another_way(self):
        self.design({"checks/answer.py": TEST, "check.py": "# the project's own\n"}, PLAN.replace("tests/", "checks/"))
        self.assertEqual(qa.last(self.work.store, qa.TESTS, "A")["files"], ["checks/answer.py"])

    def test_a_brief_that_has_lost_its_list(self):
        self.report("design", PLAN)
        self.brief("A", "# Answer\n\nIt says 42.\n")
        self.assertIn('nothing to judge A by, because its brief has no "Acceptance criteria" heading', self.refused())
        with self.assertRaisesRegex(LaneError, "nothing to judge A by"):
            self.ask("design")

    # ---- the check of the finished work

    def test_the_whole_way_to_the_queue(self):
        self.assertIn("`lane qa design`", worker.briefing(self.work, self.held, False))
        self.assertIn("`lane qa design`", worker.next_step(self.work))
        self.design()
        self.assertIn(f"write the code. The tester's tests have to pass then: {COMMAND}", worker.next_step(self.work))
        self.assertIn("Only a tester changes those", worker.briefing(self.work, self.held, False))
        self.write(self.work, "A", {"answer.txt": "42"})
        with self.assertRaisesRegex(LaneError, "First run `lane gate`"):
            self.ask("verify")
        self.build()
        self.assertIn("run `lane qa verify`", worker.next_step(self.work))
        app = self.work
        pulls.open_pull_request(app.cfg, app.store, app.repo, app.forge, self.held, "The answer", BODY)
        with self.assertRaisesRegex(LaneError, "the tester has not checked the finished work"):
            pulls.queue(app.cfg, app.store, app.repo, app.forge, self.held)

        text, _ = self.ask("verify")
        self.assertIn("Its tests: tests/answer.py  (run them with: ", text)
        self.assertIn("asked to check the finished work", worker.next_step(app))
        self.report("verify", PASSED)
        self.assertIn("every criterion passes", self.done())
        self.assertIn("then `lane queue`", worker.next_step(app))
        shown = orchestrator.show(self.app("boss"), "A")
        self.assertRegex(shown, r"Checked by its tester at \w{10}: every criterion passes\nIts report: .*A-2-verify\.md")
        pulls.queue(app.cfg, app.store, app.repo, app.forge, self.held)
        self.assertEqual(self.state("A"), lanes.QUEUED)
        orchestrator.close(self.app("boss"), "", force=True)
        self.assertEqual(len(list((self.root / ".lanecrew" / "archive").glob("*/qa/A-*.md"))), 2)

    def test_a_failed_criterion_goes_back_to_the_worker(self):
        self.design()
        self.build("41")
        self.report("verify", PASSED)
        self.assertIn("by your report nothing fails. But the tests: failed with exit code 1", self.refused())
        found = "Criterion 1: fail - it says 41\nCriterion 2: pass - 0.1 s\n* Fault 1: none of the facts is left" + " at all" * 40
        self.report("verify", found)
        self.assertRegex(self.done(), r"2 faults \(criterion 1: it says 41; none of the facts is left at all.{90,130} \.\.\.\)$")
        self.assertRegex(worker.next_step(self.work), "the tester found 2 faults .* Repair that, run `lane gate`, then run `lane qa")
        self.build("42")
        self.assertRegex(self.problem(), "the tester found 2 faults .* When that is repaired, run `lane qa verify`")
        text, path = self.ask("verify")
        self.assertIn("Checked before: ", text)
        self.assertTrue(path.endswith("A-3-verify.md"))
        self.report("verify", PASSED)
        self.done()
        self.assertEqual(self.problem(), "")

    def test_what_a_verdict_lacks(self):
        self.design()
        self.build()
        self.report("verify", "Criterion 1: looks fine\nCriterion 2: pass\n")
        text = self.refused()
        self.assertEqual(text.count("on the same line what shows it"), 2, text)
        self.report("verify", "Criterion 1: pass - seen\n")
        self.assertIn("for: nobody has to wait", self.refused())
        self.write(self.work, "A", {"more.txt": "x"})
        self.assertIn("has a new commit since this check began", self.refused())

    def test_what_nobody_could_test_is_for_the_orchestrator(self):
        self.design()
        self.build()
        self.report("verify", "Criterion 1: pass - seen\nCriterion 2: not tested - there is no watch here\nFault: none\n")
        self.assertIn("not tested: criterion 2: there is no watch here", self.done())
        self.assertEqual(self.problem(), "")
        self.assertIn("its tester could not check everything. criterion 2: there is no watch", "\n".join(self.events()))

    def test_how_agents_write(self):
        self.design()
        self.build()
        fine = (
            "\ufeffCriterion 1: pass - seen\n1. Criterion 2 (nobody waits): **Passes** - 0.1 s\nFaults: none observed (by hand)\n",
            "### Criterion 1: PASS: seen\n> **Criterion 2:** passed, 0.1 s\n- **Fault:** no new faults found.\n",
        )
        for text in fine:
            self.report("verify", text)
            self.assertIn("every criterion passes", self.done(), text)
        both = "Criterion 1: pass - seen\nCriterion 2: pass - 0.1 s\n"
        for faults in ("", "Fault:\n- it writes nothing\n", "## Faults\n\nIt writes nothing\n", "The fault from before is gone.\n"):
            self.report("verify", both + faults)
            self.assertIn("no line `Fault: <what this change breaks", self.refused(), faults)
        for fault in ("1. Fault: it writes nothing", "**Fault 2 (new):** nothing is written", "Faults: none of them is written"):
            self.report("verify", both + fault)
            self.assertIn("1 fault (", self.done(), fault)

    def test_criteria_that_change_after_the_check(self):
        self.design()
        self.build("41")
        self.report("verify", PASSED.replace("Criterion 1: pass", "Criterion 1: fail"))
        self.done()
        self.brief("A", BRIEF.replace("42", "41"))  # the orchestrator settles it
        self.assertIn("the acceptance criteria are not the ones any more", self.problem())
        self.report("amend", "The brief says 41 now.", why="the brief has changed")
        self.write(self.work, "A", {"tests/answer.py": TEST.replace("42", "41")})
        self.done()
        self.mark_tested(self.work, "A")
        self.report("verify", PASSED)
        self.done()
        self.assertEqual(self.problem(), "")

    def test_criteria_that_change_during_the_check(self):
        """A tester who reads the old ones must not pass the new ones."""
        self.design()
        self.build()
        self.report("verify", PASSED)
        self.brief("A", BRIEF.replace("longer than a second", "longer than a minute"))
        self.assertIn("The acceptance criteria have changed since this check began", self.refused())
        text, path = self.ask("verify")
        self.assertIn("longer than a minute", text)
        self.assertRegex(path, "A-3-verify")  # a report of its own, not the one of the check that is void
        self.report("verify", PASSED)
        self.done()
        self.assertEqual(self.problem(), "")

    def test_tests_that_a_tester_changes_after_the_check(self):
        self.design()
        self.build()
        self.report("verify", PASSED)
        self.done()
        self.report("amend", "The brief says 42, with or without a newline.", why="it forgets the newline")
        self.write(self.work, "A", {"tests/answer.py": TEST.replace(".read_text() ==", ".read_text().strip() ==")})
        self.done()
        self.mark_tested(self.work, "A")
        self.assertIn("a tester has changed the tests since the work was checked", self.problem())
        self.report("verify", PASSED)
        self.done()
        self.assertEqual(self.problem(), "")

    def test_a_tester_whose_lane_is_given_away_meanwhile(self):
        self.design()
        self.build()
        self.report("verify", PASSED)

        def run(cfg, command, folder, name, minutes, env, wanted):
            lanes.abandon(self.work.store, "A", "no sign of life")
            self.assertFalse(wanted())
            return jobs.Result(0, 1, Path("x.log"), "")

        with mock.patch.object(jobs, "run", run):
            self.assertIn("no longer holds A", self.refused())
        self.assertEqual(qa.last(self.work.store, qa.CHECKED, "A"), {})

    def test_a_large_change_after_the_check_is_checked_again(self):
        self.design()
        self.build()
        self.report("verify", PASSED)
        self.done()
        self.write(self.work, "A", {"more.txt": "x\n" * 30})
        self.assertEqual(self.problem(), "")
        self.write(self.work, "A", {"more.txt": "x\n" * 31})
        self.assertIn("changed by more than 30 lines since the tester checked it", self.problem())

    # ---- whose tests they are

    def test_the_worker_cannot_change_the_tests(self):
        self.design({"tests/answer.py": TEST, "tests/[id].txt": "a name with brackets"})
        self.build()
        self.write(self.work, "A", {"tests/answer.py": "", "tests/[id].txt": "", "tests/mine.py": ""})
        self.mark_tested(self.work, "A")
        self.assertIn("somebody else has changed them: tests/[id].txt, tests/answer.py. Undo that", self.problem())
        with self.assertRaisesRegex(LaneError, "these files belong to the lane's tester"):
            self.ask("verify")
        self.assertIn("Changed by somebody else: tests/[id].txt, tests/answer.py  (see: git diff", self.ask("amend", "it is wrong")[0])
        git("checkout", "HEAD~1", "--", "tests", cwd=self.folder)
        git("commit", "--quiet", "-m", "put back", cwd=self.folder)
        self.assertIn("has not checked the finished work", self.problem())

    def test_a_tester_changes_a_test_or_leaves_it(self):
        with self.assertRaisesRegex(LaneError, "nothing to amend"):
            self.ask("amend", "why")
        self.design()
        self.build()
        with self.assertRaisesRegex(LaneError, "Say what is wrong"):
            self.ask("amend")
        self.assertIn("What the worker says: it forgets the newline", self.ask("amend", "it forgets the newline")[0])
        self.report("amend", "The brief does not say that.", why="it forgets the newline")
        self.assertIn("The tests stay as they are", self.done())
        self.report("amend", "The brief says 42, with or without a newline.", why="it forgets the newline")
        self.write(self.work, "A", {"tests/answer.py": TEST.replace(".read_text() ==", ".read_text().strip() ==")})
        self.assertIn("Accepted: 1 file with tests", self.done())
        self.assertEqual(qa.last(self.work.store, qa.TESTS, "A")["command"], COMMAND)
        with self.assertRaisesRegex(LaneError, "has its tests already: tests/answer.py"):
            self.ask("design")
        self.assertIn("has not checked the finished work", self.problem())

    def test_a_tester_that_is_lost_in_the_middle_of_a_change(self):
        self.design()
        self.build()
        self.ask("amend", "it forgets the newline")
        self.write(self.work, "A", {"tests/answer.py": TEST.replace(".read_text() ==", ".read_text().strip() ==")})
        self.assertIn("somebody else has changed them", self.problem())
        self.assertIn("Changed by somebody else: tests/answer.py", self.ask("amend", "it forgets the newline")[0])
        self.report("amend", "That is right.", why="it forgets the newline")
        self.assertIn("Accepted: 1 file with tests", self.done())
        self.assertIn("has not checked the finished work", self.problem())

    def test_another_command_is_tried_before_it_counts(self):
        self.design()
        self.build("41")
        self.report("amend", "Command: unchanged-or-so\n", why="it needs an option")
        self.refused()
        self.assertEqual(qa.last(self.work.store, qa.TESTS, "A")["command"], COMMAND)
        better = COMMAND.replace("tests/", "-B tests/")
        self.report("amend", f"Command: {better}\n", why="it needs an option")
        self.assertIn("the answer is 41", self.refused())  # it runs them, and the tester sees how they fail
        self.done("the answer is not right yet")
        self.assertEqual(qa.last(self.work.store, qa.TESTS, "A")["command"], better)

    # ---- the main branch moves on

    def test_what_comes_from_main_is_no_change_to_the_tests(self):
        lines = [f"# line {number}\n" for number in range(9)]
        self.on_main({"tests/shared.py": "".join(lines), "tests/moved.py": "".join(lines).replace("line", "row")})
        ours = {"tests/shared.py": "".join([*lines, "# ours\n"]), "tests/moved.py": "".join([*lines, "# ours\n"]).replace("line", "row")}
        self.design({"tests/answer.py": TEST, **ours})
        self.assertTrue(self.on_main({"tests/shared.py": "".join(["# theirs\n", *lines])}, move=("tests/moved.py", "tests/new.py")))
        self.build()
        self.assertIn("has not checked the finished work", self.problem())
        self.assertFalse(self.on_main({"tests/shared.py": "".join(["# theirs\n", *lines, "# theirs\n"])}))
        self.write(self.work, "A", {"tests/shared.py": "".join(["# theirs\n", *lines, "# theirs\n", "# ours\n"])})
        self.assertIn("somebody else has changed them: tests/shared.py.", self.problem())
        self.report("amend", "Both lines are there.", why="main has changed the same place")
        self.assertIn("Accepted", self.done())
        self.assertIn("has not checked the finished work", self.problem())

    def test_a_lane_that_does_not_need_its_tester_any_more(self):
        self.ask("design")
        self.plan({"id": "A"}, start=False)
        self.brief("A", BRIEF)
        self.assertIn("nothing is committed yet. Work through the brief", worker.next_step(self.work))
        self.assertNotIn("tester", worker.briefing(self.work, self.held, False))
        self.assertEqual(self.problem(), "")


class WithoutTester(ProjectTest):
    def test_a_lane_without_one_can_still_be_checked(self):
        self.plan("A")
        app, held = self.take("A", "s1")
        self.write(app, "A", {"facts/a.txt": "3\n"})
        self.assertEqual(qa.problem(app.cfg, app.store, app.repo, "A", app.repo.rev("lane/A")), "")
        self.assertEqual(jobs.gate(app.cfg, app.store, app.repo, held, "s1").code, 0)
        self.assertNotIn("Its tests", qa.ask(app, held, "verify"))
        app.cfg.path("qa", "A-1-verify.md").write_text("Criterion 1: pass - it does\nFault: none", encoding="utf-8")
        self.assertIn("every criterion passes", qa.done(app, held))
        self.assertEqual(inbox.pending(app.store), [])

    def test_what_the_plan_may_say(self):
        found = plan.parse({"name": "x", "lane": [{"id": "A", "qa": "true"}, {"id": "B", "qa": True}, {"id": "C"}]})
        self.assertEqual(found.errors, ("A: qa must be true or false",))
        self.assertEqual([lane.qa for lane in found.lanes], [True, True, False])  # a slip does not switch the tester off


if __name__ == "__main__":
    unittest.main()
