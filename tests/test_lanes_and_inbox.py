"""Who holds a lane, what is said to whom, and that several processes at once never break either."""

import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing

from lanecrew import inbox, lanes
from lanecrew.errors import NOT_YOURS, LaneError
from lanecrew.store import Store

from support import ProjectTest


class Holding(ProjectTest):
    def test_a_lane_goes_to_the_session_it_was_offered_to(self):
        boss = self.plan("A")
        lanes.register(boss.store, "s1")
        lanes.register(boss.store, "s2")
        self.assertEqual(boss.advance().release, [("A", "s1")])
        with self.assertRaisesRegex(LaneError, "No lane is offered to this session"):
            lanes.claim(boss.store, "s2")
        self.assertEqual(lanes.claim(boss.store, "s1").lane, "A")
        self.assertEqual(lanes.claim(boss.store, "s1").lane, "A")  # twice is harmless
        self.assertEqual(self.state("A"), lanes.WORKING)

    def test_an_offer_that_was_taken_back_cannot_be_claimed(self):
        boss = self.plan("A")
        lanes.register(boss.store, "s1")
        boss.advance()
        lanes.withdraw(boss.store, "A", "too slow")
        self.assertEqual(self.state("A"), lanes.WAITING)
        with self.assertRaises(LaneError):
            lanes.claim(boss.store, "s1")

    def test_a_session_that_was_given_up_on_is_refused_from_then_on(self):
        boss = self.plan("A")
        app, held = self.take("A", "old")
        lanes.abandon(boss.store, "A", "no sign of life")
        self.assertEqual(self.state("A"), lanes.HANDOVER)
        _, new = self.take("A", "new")
        self.assertEqual((new.kind, new.run > held.run), ("handover", True))
        with self.assertRaises(LaneError) as caught:
            lanes.require(app.store, "old")
        self.assertEqual(caught.exception.code, NOT_YOURS)
        self.assertIn("no longer holds A", str(caught.exception))
        with self.assertRaises(LaneError):
            lanes.end(app.store, held, lanes.QUEUED)
        self.assertEqual(lanes.held(app.store, "new").lane, "A")

    def test_one_that_was_given_up_on_in_the_middle_of_a_command_changes_nothing(self):
        """Also before another session has the lane: nobody has asked for what this one still says."""
        boss = self.plan("A")
        app, held = self.take("A", "old")
        lanes.abandon(boss.store, "A", "no sign of life")
        self.assertFalse(lanes.holds(app.store, held))
        with self.assertRaisesRegex(LaneError, "no longer holds A") as caught:
            lanes.end(app.store, held, lanes.QUEUED)
        self.assertEqual((caught.exception.code, self.state("A")), (NOT_YOURS, lanes.HANDOVER))

    def test_taking_over_a_lane(self):
        self.plan("A")
        app, _ = self.take("A", "before-clear")
        mine = lanes.takeover(app.store, "A", "after-clear", "my session id changed")
        self.assertEqual((mine.lane, lanes.held(app.store, "before-clear")), ("A", None))

    def test_a_person_acts_for_a_lane_by_naming_it(self):
        self.plan("A", "B")
        app, _ = self.take("A", "s1")
        self.assertEqual(lanes.require(app.store, "", "A").session, "s1")
        for lane, words in (("", "Which lane"), ("B", "no session is working on it"), ("C", "There is no lane C")):
            with self.assertRaisesRegex(LaneError, words):
                lanes.require(app.store, "", lane)

    def test_lanes_can_join_and_leave_a_running_batch(self):
        self.plan("A", "B")
        self.take("A")
        boss = self.plan("A", "C")
        ids = {row["id"] for row in boss.store.all("SELECT id FROM lanes")}
        self.assertEqual(ids, {"A", "C"})  # B never ran, so it leaves with its line in the plan


class Talking(ProjectTest):
    def test_an_event_is_told_once_until_it_was_handled(self):
        store = self.plan("A").store
        self.assertTrue(inbox.raise_event(store, "k", "first", every=60))
        self.assertFalse(inbox.raise_event(store, "k", "again", every=60))
        inbox.lease(store, inbox.unread(store))
        self.assertEqual((len(inbox.unread(store)), len(inbox.pending(store))), (0, 1))
        self.assertEqual((inbox.acknowledge(store, []), inbox.acknowledge(store, [1])), (1, 0))
        self.assertFalse(inbox.raise_event(store, "k", "too soon", every=60))
        self.clock.forward(minutes=2)
        self.assertTrue(inbox.raise_event(store, "k", "still so", every=60))

    def test_an_event_that_was_read_but_not_handled_comes_back(self):
        store = self.plan("A").store
        inbox.raise_event(store, "k", "text")
        inbox.lease(store, inbox.unread(store))
        self.clock.forward(minutes=31)
        self.assertEqual([event["text"] for event in inbox.unread(store)], ["text"])

    def test_a_message_is_delivered_once(self):
        store = self.plan("A").store
        inbox.tell(store, "A", "look at the API again")
        self.assertEqual(inbox.take_messages(store, "A"), ["look at the API again"])
        self.assertEqual(inbox.take_messages(store, "A"), [])
        with self.assertRaisesRegex(LaneError, "There is no lane B"):
            inbox.tell(store, "B", "hello")

    def test_an_answer_wakes_the_lane_that_stopped_for_it(self):
        boss = self.plan("A", "B")
        a, held_a = self.take("A")
        self.take("B")
        first = inbox.ask(boss.store, "A", "Blue or green?", ["blue", "green"], "blue", "the header")
        second = inbox.ask(boss.store, "B", "Now or later?", [], "", "")
        lanes.end(a.store, held_a, lanes.PAUSED, inbox.paused_for(first))
        self.assertIn("option 2: green", inbox.pending(boss.store)[0]["text"])
        with self.assertRaisesRegex(LaneError, "empty"):
            inbox.ask(boss.store, "A", " \n", [], "", "")
        inbox.answer(boss.store, second, "later")
        inbox.answer(boss.store, first, "2")  # the number of an option
        self.assertEqual((self.state("A"), self.state("B")), (lanes.RESUME, lanes.WORKING))
        self.assertIn("green", self.row("A")["reason"])
        self.assertIn("later", inbox.take_messages(boss.store, "B")[0])
        self.assertEqual((inbox.pending(boss.store), inbox.open_questions(boss.store)), ([], []))
        with self.assertRaisesRegex(LaneError, "already answered: option 2: green"):
            inbox.answer(boss.store, first, "blue")


class Storage(ProjectTest):
    def test_a_change_that_fails_half_way_leaves_nothing_behind(self):
        store = self.app().store
        with self.assertRaises(ZeroDivisionError):
            with store.tx():
                store.set("a", 1)
                with store.tx():  # joins the outer one
                    store.set("b", 2)
                raise ZeroDivisionError
        self.assertEqual((store.get("a"), store.get("b")), (None, None))
        store.set("a", {"x": [1]})
        with closing(Store(store.path)) as another:
            self.assertEqual(another.get("a"), {"x": [1]})

    def test_it_goes_on_after_a_change_that_could_not_be_written(self):
        """Without a write-ahead log, somebody who reads at that moment is in the way."""
        path = self.root.parent / "other.db"
        with closing(Store(path)) as store:
            store.db.execute("PRAGMA journal_mode=DELETE")
            store.db.execute("PRAGMA busy_timeout=50")
            with closing(sqlite3.connect(path, isolation_level=None)) as reader:
                reader.execute("BEGIN")
                reader.execute("SELECT * FROM lanes").fetchall()
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    with store.tx():
                        store.set("a", 1)
                reader.execute("COMMIT")
            with store.tx():
                store.set("b", 2)
            self.assertEqual((store.get("a"), store.get("b")), (None, 2))

    def test_processes_that_release_at_the_same_moment_never_give_a_lane_away_twice(self):
        names = [f"L{number}" for number in range(6)]
        boss = self.plan(*names, cap=6, start=False)
        for number in range(6):
            lanes.register(boss.store, f"s{number}")
        boss.store.set("batch", {"state": "running"})
        code = "import sys, pathlib; from lanecrew.app import App; App(pathlib.Path(sys.argv[1]), 'x').advance()"
        running = [subprocess.Popen([sys.executable, "-c", code, str(self.root)], stderr=subprocess.PIPE) for _ in range(5)]
        for process in running:
            self.assertEqual((process.communicate()[1], process.returncode), (b"", 0))
        runs = boss.store.all("SELECT lane, session FROM runs")
        self.assertEqual((sorted(run["lane"] for run in runs), len({run["session"] for run in runs})), (names, 6))


if __name__ == "__main__":
    unittest.main()
