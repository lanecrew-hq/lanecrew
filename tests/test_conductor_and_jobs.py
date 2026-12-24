"""The conductor's care for sessions, and long commands with their line and their logs."""

import contextlib
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

from lanecrew import inbox, jobs, lanes, orchestrator
from lanecrew.app import App
from lanecrew.conductor import Conductor, Replaced, fill
from lanecrew.errors import LaneError
from lanecrew.mergequeue import MergeQueue

from support import ProjectTest, git


class ConductorTest(ProjectTest):
    """A conductor that shares the test's clock and keeps what it says."""

    def conductor(self):
        conductor = Conductor(self.root, say=self.said.append)
        self.addCleanup(lambda: conductor.store.close())
        conductor.app.store.now = self.clock
        settings = conductor.settings

        def reload():
            settings()
            conductor.app.store.now = self.clock  # each pass opens the state anew, with the real clock

        reload.__name__ = "settings"
        conductor.settings = reload
        return conductor

    def setUp(self):
        super().setUp()
        self.said = []


class Care(ConductorTest):
    def test_an_offer_that_nobody_takes_goes_to_the_next_session(self):
        boss = self.plan("A")
        lanes.register(boss.store, "gone")
        boss.advance()
        conductor = self.conductor()
        conductor.one_pass()
        self.clock.forward(minutes=4)
        conductor.one_pass()
        self.assertEqual(self.state("A"), lanes.RELEASED)
        for _ in range(2):
            self.clock.forward(minutes=4)
            conductor.one_pass()
        self.assertEqual(self.state("A"), lanes.WAITING)
        self.assertIn("A was offered to session gone, which did not take it", self.events()[0])
        self.take("A", "next")

    def test_an_offer_that_is_taken_in_the_last_moment_stays(self):
        boss = self.plan("A")
        lanes.register(boss.store, "s1")
        boss.advance()
        conductor, session = self.conductor(), self.app("s1")
        conductor.one_pass()
        self.clock.forward(minutes=20)
        begin = conductor.store.tx

        def tx():
            lanes.claim(session.store, "s1")
            return begin()

        with mock.patch.object(conductor.store, "tx", tx):
            conductor.health()
        self.assertEqual((self.state("A"), self.events()), (lanes.WORKING, []))

    def silent_for(self, conductor, minutes):
        for _ in range(int(minutes // 4)):
            self.clock.forward(minutes=4)
            conductor.one_pass()

    def test_a_session_that_falls_silent_is_reported_but_never_replaced_by_itself(self):
        self.plan("A")
        app, _ = self.take("A", "s1")
        conductor = self.conductor()
        conductor.one_pass()
        self.silent_for(conductor, 40)
        self.assertEqual(self.events(), [])
        self.silent_for(conductor, 12)
        self.assertIn("A: its session s1 has shown no sign of life for", self.events()[0])
        self.assertIn("lane abandon A", self.events()[0])
        self.assertEqual(self.state("A"), lanes.WORKING)

    def test_a_session_whose_job_runs_is_not_silent(self):
        self.plan("A")
        app, _ = self.take("A", "s1")
        conductor = self.conductor()
        with mock.patch.object(jobs, "running", return_value=True):
            conductor.one_pass()
            self.silent_for(conductor, 80)
        self.assertEqual(self.events(), [])

    def test_a_computer_that_slept_does_not_make_everyone_look_dead(self):
        self.plan("A")
        self.take("A", "s1")
        conductor = self.conductor()
        conductor.one_pass()
        self.clock.forward(minutes=600)
        conductor.one_pass()
        self.assertEqual(self.events(), [])

    def test_people_are_told_when_a_lane_finds_no_session(self):
        self.plan({"id": "A", "model": "opus"}, "B")
        conductor = self.conductor()
        conductor.one_pass()
        self.assertEqual(self.events(), [])
        self.clock.forward(minutes=4)
        conductor.one_pass()
        (text,) = self.events()
        self.assertIn("no session waits for them: A (opus), B", text)
        self.assertIn("lane guide worker", text)

    def test_only_one_conductor_runs(self):
        first, second = self.conductor(), self.conductor()
        first._take_place()
        first._beat()
        with self.assertRaisesRegex(LaneError, "A conductor is running already"):
            second.run(once=True)
        self.clock.forward(minutes=10)  # the first one hangs, or the computer sleeps
        second._take_place()
        second._beat()
        first._take_place = lambda: None  # it had its place long ago
        first.run()
        self.assertIn("Another conductor has taken over from this one", self.said[-1])
        self.assertEqual(second.store.get("conductor")["token"], second.token)

    def test_one_that_was_replaced_stops_between_two_steps_of_the_queue(self):
        """A step can take minutes. Two of them would land work at the same time."""
        first, second, steps = self.conductor(), self.conductor(), []

        def step(queue):
            steps.append(queue)
            self.clock.forward(minutes=10)
            second._take_place()
            second._beat()
            return True

        first._take_place()
        with mock.patch.object(MergeQueue, "step", step), self.assertRaises(Replaced):
            first.one_pass()
        self.assertEqual(len(steps), 1)

    def test_the_orchestrator_hears_that_no_conductor_runs(self):
        self.plan("A")
        app = self.app("boss")
        with mock.patch.multiple(orchestrator, POLL_SECONDS=0.01, CONDUCTOR_SECONDS=0):
            _, text = orchestrator.wait_inbox(app, minutes=1)
        self.assertIn("The conductor is not running, so nothing lands", text)
        self.conductor()._take_place()
        self.assertEqual(self.events(), [])  # that is settled

    def test_a_conductor_that_was_killed_makes_room_at_once(self):
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        conductor = self.conductor()
        conductor._take_place()
        conductor._beat()
        self.assertTrue(self.app().conductor_runs())
        state = {"token": "of the killed one", "pid": gone.pid, "beat": self.clock()}
        conductor.store.set("conductor", state)
        self.assertFalse(self.app().conductor_runs())
        self.conductor()._take_place()

    def test_a_part_that_fails_does_not_stop_the_others(self):
        self.plan("A")
        lanes.register(self.app().store, "s1")
        conductor = self.conductor()

        def queue():
            raise OSError("no network")

        conductor.queue = queue
        conductor.one_pass()
        self.assertEqual(self.state("A"), lanes.RELEASED)
        self.assertIn("no network", "\n".join(self.said))
        self.clock.forward(minutes=4)
        conductor.one_pass()
        self.assertFalse(any("conductor" in text for text in self.events()))
        for _ in range(2):
            self.clock.forward(minutes=4)
            conductor.one_pass()
        self.assertTrue(any("The conductor has not managed its queue step for" in text for text in self.events()))

    def test_settings_with_a_mistake_keep_the_last_good_ones(self):
        conductor = self.conductor()
        path = self.root / "lanecrew.toml"
        good = path.read_text(encoding="utf-8")
        path.write_text(good + "\n[conductor]\nstale_minutes = 5\n", encoding="utf-8")
        conductor.one_pass()
        path.write_text(good + "\n[conductor]\nstale_minuts = 9\n", encoding="utf-8")
        conductor.one_pass()
        self.assertEqual(conductor.app.cfg.conductor.stale_minutes, 5)
        self.assertIn("did you mean stale_minutes?", "\n".join(self.said))


class Commands(ConductorTest):
    """Sessions and notices started with the user's own commands."""

    def test_a_session_is_started_for_a_lane_that_has_none(self):
        out = self.root.parent / "started.json"
        code = "import json, sys; open(sys.argv[1], 'a').write(json.dumps(sys.argv[2:]) + chr(10))"
        command = [sys.executable, "-c", code, str(out), "{prompt}", "--model", "{model}", "--effort", "{effort}"]
        with open(self.root / "lanecrew.toml", "a", encoding="utf-8") as file:
            file.write(f"\n[launch]\ncommand = {json.dumps(command)}\n")
        self.plan({"id": "A", "model": "opus"})
        conductor = self.conductor()
        conductor.one_pass()
        conductor.one_pass()  # it does not start another one while the first may still be on its way
        for _ in range(100):
            if out.exists() and out.read_text().endswith("\n"):
                break
            time.sleep(0.1)
        (line,) = out.read_text().splitlines()
        prompt, *options = json.loads(line)
        self.assertIn("lane work --lane A", prompt)
        self.assertEqual(options, ["--model", "opus"])  # no effort was asked for, so the option is gone too

    def test_urgent_events_reach_a_person_once(self):
        out = self.root.parent / "notices.txt"
        code = "import sys; open(sys.argv[1], 'a').write(sys.argv[2] + chr(10))"
        with open(self.root / "lanecrew.toml", "a", encoding="utf-8") as file:
            file.write(f"\n[notify]\ncommand = {json.dumps([sys.executable, '-c', code, str(out), '{text}'])}\n")
        store = self.plan("A").store
        self.take("A")
        inbox.raise_event(store, "a", "look now", urgent=True)
        inbox.raise_event(store, "b", "it can wait")
        conductor = self.conductor()
        conductor.one_pass()
        conductor.one_pass()
        self.assertEqual(out.read_text(), "look now\n")

    def test_filling_in_a_command(self):
        words = fill(["tool", "--name", "{lane}", "-m", "{model}", "say {text}!"], lane="A", model="", text="hi")
        self.assertEqual(words[1:], ["--name", "A", "say hi!"])


class Jobs(ProjectTest):
    def run_python(self, code, **options):
        return jobs.run(self.app().cfg, [sys.executable, "-c", code], self.root, "a job", **options)

    def test_success_is_one_line_however_much_was_printed(self):
        text = jobs.report(self.run_python("print('x' * 100000)"), "The build")
        self.assertRegex(text, r'^The build: passed in \d+ s, and ended with "x{120}"\. Log: \S+a-job-\S+\.log$')
        self.assertRegex(jobs.report(self.run_python(""), "The build"), r"^The build: passed in \d+ s\. Log: \S+$")

    def test_a_failure_shows_the_end_of_the_log(self):
        result = self.run_python("print(chr(10).join(map(str, range(9999)))); raise SystemExit(3)")
        self.assertEqual((result.code, result.tail.splitlines()[-1], len(result.tail.splitlines())), (3, "9998", 30))
        self.assertIn("failed with exit code 3", jobs.report(result, "The build"))

    def test_two_commands_in_the_same_second_write_two_logs(self):
        with mock.patch.object(jobs.time, "strftime", return_value="now"):
            logs = {self.run_python(f"print({number})").log.name for number in range(3)}
        self.assertEqual(logs, {"a-job-now.log", "a-job-now-2.log", "a-job-now-3.log"})

    def test_a_time_limit_ends_everything_the_command_started(self):
        marker = self.root / "alive.txt"
        child = f"import time, pathlib; time.sleep(3); pathlib.Path({str(marker)!r}).write_text('x')"
        result = self.run_python(f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}])", minutes=1 / 60)
        self.assertEqual(result.code, jobs.TIMED_OUT)
        time.sleep(3.5)
        self.assertFalse(marker.exists())

    def test_what_has_lost_its_parent_is_ended_too(self):
        begun, marker = self.root / "begun.txt", self.root / "alive.txt"
        child = f"import time, pathlib; pathlib.Path({str(begun)!r}).touch(); time.sleep(3); pathlib.Path({str(marker)!r}).touch()"
        between = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {child!r}])"
        code = f"import subprocess, sys, time; subprocess.run([sys.executable, '-c', {between!r}]); time.sleep(600)"
        self.assertEqual(self.run_python(code, minutes=2, wanted=lambda: not begun.exists()).code, jobs.STOPPED)
        time.sleep(3.5)
        self.assertFalse(marker.exists())

    def test_what_a_command_leaves_running_on_purpose_stays(self):
        """Some build tools keep a process for the next build."""
        marker = self.root / "alive.txt"
        child = f"import time, pathlib; time.sleep(2); pathlib.Path({str(marker)!r}).write_text('x')"
        result = self.run_python(f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {child!r}])")
        self.assertEqual(result.code, 0)
        for _ in range(300):
            if marker.exists():
                break
            time.sleep(0.1)
        self.assertTrue(marker.exists())

    def test_a_line_goes_through_the_shell_and_a_list_does_not(self):
        cfg = self.app().cfg
        self.assertEqual(jobs.run(cfg, "echo hello && exit 4", self.root, "line").tail.strip(), "hello")
        result = jobs.run(cfg, ["there-is-no-such-program"], self.root, "list")
        self.assertEqual(result.code, jobs.NOT_STARTED)
        self.assertIn("Could not start", jobs.report(result, "It"))

    def test_a_program_of_the_project_is_the_one_in_the_worktree(self):
        """Not the one in the folder where somebody has called `lane`."""
        cfg, copy = self.app().cfg, self.root / "copy"
        name, text = ("tool.cmd", "@echo of {}\n") if os.name == "nt" else ("tool.sh", "#!/bin/sh\necho of {}\n")
        copy.mkdir()
        for folder in (self.root, copy):
            (folder / name).write_text(text.format(folder.name), encoding="utf-8", newline="\n")
            (folder / name).chmod(0o755)
        with contextlib.chdir(self.root):
            self.assertEqual(jobs.run(cfg, [f"./{name}"], copy, "tool").tail.strip(), "of copy")
            (copy / name).unlink()
            self.assertEqual(jobs.run(cfg, [f"./{name}"], copy, "tool").code, jobs.NOT_STARTED)

    def test_one_at_a_time_in_the_order_they_came(self):
        order, said, all_in_line = [], [], threading.Event()

        def job(name):
            app = App(self.root, name, self.clock)
            with jobs.ticket(app.cfg, app.store, name, name, "a build", "gate", 1, said.append):
                order.append(name)
                all_in_line.wait(30)
                order.append(name)
            app.store.close()

        def until(there):
            for _ in range(600):
                if there():
                    return
                time.sleep(0.05)
            self.fail("it took too long")

        with mock.patch.object(jobs, "POLL_SECONDS", 0.05):
            threads = [threading.Thread(target=job, args=(name,)) for name in ("A", "B", "C")]
            threads[0].start()
            until(lambda: order == ["A"])
            for number, thread in enumerate(threads[1:], 1):
                thread.start()
                until(lambda number=number: len(said) == number)
            all_in_line.set()
            for thread in threads:
                thread.join(30)
        self.assertEqual(order, ["A", "A", "B", "B", "C", "C"])
        self.assertEqual(said[0], "Waiting in line behind A, which is busy with: a build. This goes on by itself.")

    def test_a_job_that_died_does_not_block_the_line(self):
        app = self.app()
        sql = "INSERT INTO tickets (lock, lane, session, what, queued, beat) VALUES ('gate', 'X', 'x', 'a build', 0, ?)"
        app.store.run(sql, self.clock() - 120)
        with mock.patch.object(jobs, "POLL_SECONDS", 0.01):
            with jobs.ticket(app.cfg, app.store, "A", "s1", "a build", "gate", 1, lambda text: None):
                self.assertTrue(jobs.running(app.store, "s1"))
        self.assertFalse(jobs.running(app.store, "s1"))

    def test_a_job_that_slept_with_the_computer_keeps_its_place(self):
        store, looks = self.app().store, Counter()
        sql = "INSERT INTO tickets (lock, lane, session, what, queued, beat) VALUES ('gate', 'X', 'x', 'a build', 0, ?)"
        first, second = (store.run(sql, self.clock() - age).lastrowid for age in (3600, 0))
        for _ in range(jobs.DEAD_LOOKS - 1):
            self.assertFalse(jobs._granted(store, second, "gate", 1, looks))
        store.run("UPDATE tickets SET beat = ? WHERE id = ?", self.clock(), first)  # it woke up a little later
        for _ in range(jobs.DEAD_LOOKS):
            self.assertFalse(jobs._granted(store, second, "gate", 1, looks))


class QueueCheck(ProjectTest):
    """The queue's own test of a commit, when there is no GitHub that does it."""

    def commit(self, check):
        (self.root / "check.py").write_text(check, encoding="utf-8")
        git("commit", "--quiet", "-am", "another check", cwd=self.root)
        return git("rev-parse", "HEAD", cwd=self.root).strip()

    def check(self, commit, setup=""):
        app = self.app()
        app.cfg.project.setup = setup
        app.store.set("queue_check", {"commit": commit, "at": self.clock()})
        with mock.patch.object(jobs, "POLL_SECONDS", 0.05):
            result = jobs.queue_check(app.cfg, app.store, app.repo, commit)
        return result, jobs.latest_receipt(app.store, "queue", commit)

    def test_it_sees_only_what_is_committed(self):
        """In a lane's own worktree a gate can pass because of a file that Git ignores."""
        good = git("rev-parse", "main", cwd=self.root).strip()
        self.assertTrue(self.check(good)[1]["ok"])
        (self.root / "ignored.txt").write_text("x", encoding="utf-8")
        self.assertFalse(self.check(self.commit("open('ignored.txt')\n"))[1]["ok"])

    def test_one_that_changes_files_has_not_tested_the_commit(self):
        writes = "open('shared.txt', 'a').write('x')\n"
        good = git("rev-parse", "main", cwd=self.root).strip()
        for commit, setup, who in (
            (self.commit(writes), "", "the gate command"),
            (good, [sys.executable, "-c", writes], "the setup command"),
        ):
            self.assertFalse(self.check(commit, setup)[1]["ok"], who)
            verdict = self.app().forge.checks(commit)
            self.assertEqual(verdict.state, "red")
            self.assertIn(f"{who}, because it changed files that Git tracks: shared.txt", verdict.detail)

    def test_a_setup_that_fails_is_named_as_the_reason(self):
        good = git("rev-parse", "main", cwd=self.root).strip()
        self.assertFalse(self.check(good, [sys.executable, "-c", "raise SystemExit(3)"])[1]["ok"])
        self.assertIn("the setup command, log ", self.app().forge.checks(good).detail)

    def test_one_that_nobody_needs_any_more_is_stopped(self):
        commit, begun = self.commit("import time\ntime.sleep(60)\n"), time.monotonic()

        def drop():
            app = App(self.root, "", self.clock)
            while not list(app.cfg.path("logs").glob("queue-check-*")):
                time.sleep(0.05)
            app.store.set("queue_check", None)
            app.store.close()

        thread = threading.Thread(target=drop)
        thread.start()
        self.assertEqual(self.check(commit), (None, None))
        thread.join()
        self.assertLess(time.monotonic() - begun, 50)

    def test_the_folder_is_used_by_one_at_a_time(self):
        """The test of a batch that was dropped may still run when the next one begins, and lanes may share the machine."""
        app, said = self.app(), []
        app.cfg.gate.parallel = 2
        commit = git("rev-parse", "main", cwd=self.root).strip()
        app.store.set("queue_check", {"commit": commit, "at": self.clock()})
        checkout = app.repo.git

        def git_call(*words, **options):
            if words[0] == "worktree" and "add" in words:
                rows = app.store.all("SELECT lock, granted FROM tickets WHERE granted IS NOT NULL")
                said.extend(sorted(row["lock"] for row in rows))
            return checkout(*words, **options)

        app.repo.git = git_call
        jobs.queue_check(app.cfg, app.store, app.repo, commit)
        self.assertEqual(said, sorted(["gate", jobs.QUEUE_FOLDER]))
        self.assertEqual(jobs.live(app.store), [])


class Beats(ProjectTest):
    def test_a_session_name_is_safe_as_a_file_name(self):
        cfg = self.app().cfg
        jobs.beat(cfg, "../a b/c")
        self.assertEqual([path.name for path in Path(cfg.path("beats")).iterdir()], [".._a_b_c"])


if __name__ == "__main__":
    unittest.main()
