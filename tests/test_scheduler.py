"""The release rules, on the pure function: no files, no Git, no clock."""

import unittest

from lanecrew import lanes
from lanecrew.plan import Lane, Plan
from lanecrew.scheduler import decide


def worker(session, lane="", model="", effort="", since=0):
    return {"session": session, "lane": lane, "model": model, "effort": effort, "run": None, "since": since}


def look(planned, workers=(), cap=3, fixups=0, passed=(), held="", holds=None, reasons=None, brief_problem=lambda lane: "", **states):
    rows = {}
    for lane in planned:
        state, hold, reason = states.get(lane.id, lanes.WAITING), (holds or {}).get(lane.id, ""), (reasons or {}).get(lane.id, "")
        rows[lane.id] = {"id": lane.id, "state": state, "hold": hold, "reason": reason, "run": None}
    return decide(Plan("p", lanes=tuple(planned)), rows, list(workers), set(passed), cap, fixups, held, brief_problem)


class Order(unittest.TestCase):
    def test_plan_order_is_priority_order(self):
        found = look([Lane("A"), Lane("B"), Lane("C")], [worker("s1"), worker("s2", since=1)], cap=2)
        self.assertEqual(found.release, [("A", "s1"), ("B", "s2")])
        self.assertEqual(found.waits, {"C": "every place is taken"})

    def test_work_that_came_back_goes_before_new_work(self):
        planned = [Lane("NEW"), Lane("HANDED"), Lane("BACK")]
        found = look(planned, [worker("s1")], cap=1, HANDED=lanes.HANDOVER, BACK=lanes.RESUME)
        self.assertEqual(found.release, [("BACK", "s1")])

    def test_finished_and_queued_lanes_are_left_alone(self):
        found = look([Lane("A"), Lane("B"), Lane("C")], [worker("s1")], A=lanes.DONE, B=lanes.QUEUED, C=lanes.PAUSED)
        self.assertEqual((found.release, found.waits), ([], {}))


class Blocked(unittest.TestCase):
    def test_a_lane_waits_until_everything_it_depends_on_has_landed(self):
        planned = [Lane("A"), Lane("B"), Lane("C", deps=("A", "B"))]
        found = look(planned, [worker("s1")], A=lanes.DONE, B=lanes.QUEUED)
        self.assertEqual(found.waits["C"], "after B")
        self.assertEqual(look(planned, [worker("s1")], A=lanes.DONE, B=lanes.DONE).release, [("C", "s1")])

    def test_a_checkpoint_is_reported_only_when_nothing_else_is_missing(self):
        planned = [Lane("A"), Lane("B", deps=("A",), checkpoint="schema"), Lane("C", checkpoint="schema")]
        self.assertEqual(look(planned).checkpoints, {"schema": ["C"]})
        self.assertEqual(look(planned).waits["B"], "after A, then checkpoint schema")
        self.assertEqual(look(planned, A=lanes.DONE).checkpoints, {"schema": ["B", "C"]})
        self.assertEqual(look(planned, [worker("s1")], passed=["schema"], A=lanes.DONE).release, [("B", "s1")])

    def test_holds(self):
        planned = [Lane("A"), Lane("B")]
        found = look(planned, [worker("s1")], holds={"A": "wait for the design"})
        self.assertEqual((found.release, found.waits["A"]), ([("B", "s1")], "held: wait for the design"))
        self.assertEqual(look(planned, [worker("s1")], held="lunch").release, [])

    def test_a_lane_without_a_finished_brief_does_not_start(self):
        found = look([Lane("A"), Lane("B")], [worker("s1")], brief_problem=lambda lane: "is missing" if lane == "A" else "")
        self.assertEqual(found.release, [("B", "s1")])
        self.assertEqual((found.unbriefed, found.waits["A"]), ({"A": "is missing"}, "its brief is missing"))


class Files(unittest.TestCase):
    def test_two_lanes_that_own_the_same_files_do_not_run_together(self):
        planned = [Lane("A", owns=("src/api/**",)), Lane("B", owns=("src/api/users.py",)), Lane("C", owns=("docs/**",))]
        found = look(planned, [worker("s1"), worker("s2", since=1)])
        self.assertEqual(found.release, [("A", "s1"), ("C", "s2")])
        self.assertEqual(found.waits["B"], "A works on src/api/users.py now")

    def test_nor_does_one_that_comes_back(self):
        """Both could run a migration of the same database."""
        planned = [Lane("A", owns=("db:migrations",)), Lane("B", owns=("db:migrations",))]
        for reason in ("question 1 is answered", f"{lanes.SENT_BACK} #1 back: the checks failed"):
            found = look(planned, [worker("s1")], fixups=1, reasons={"B": reason}, A=lanes.WORKING, B=lanes.RESUME)
            self.assertEqual((found.release, found.waits), ([], {"B": "A works on db:migrations now"}))


class Places(unittest.TestCase):
    def test_only_repairs_for_the_queue_may_go_above_the_cap(self):
        planned = [Lane("A"), Lane("B"), Lane("C"), Lane("D"), Lane("E")]
        states = {"A": lanes.WORKING, "B": lanes.RESUME, "C": lanes.RESUME, "D": lanes.RESUME}
        reasons = {"B": "question 1 is answered", **dict.fromkeys("CD", f"{lanes.SENT_BACK} #1 back: the checks failed")}
        found = look(planned, [worker("s1"), worker("s2"), worker("s3")], cap=1, fixups=1, reasons=reasons, **states)
        self.assertEqual(found.release, [("C", "s1")])
        self.assertEqual(found.waits, dict.fromkeys("BDE", "every place is taken"))

    def test_an_offered_lane_takes_a_place(self):
        self.assertEqual(look([Lane("A"), Lane("B")], [worker("s1")], cap=1, A=lanes.RELEASED).release, [])


class Sessions(unittest.TestCase):
    def test_a_session_that_waits_for_a_lane_by_name_gets_that_one_and_no_other(self):
        found = look([Lane("A"), Lane("B")], [worker("s1", lane="B")])
        self.assertEqual((found.release, found.wanting), ([("B", "s1")], ["A"]))

    def test_model_family_and_effort_must_fit_when_both_sides_name_them(self):
        planned = [Lane("A", model="opus"), Lane("B", model="sonnet", effort="high")]
        workers = [worker("s1", model="claude-sonnet-9", effort="low"), worker("s2", model="claude-sonnet-9", effort="high")]
        found = look(planned, workers)
        self.assertEqual((found.release, found.wanting), ([("B", "s2")], ["A"]))
        self.assertEqual(found.waits["A"], "needs a session (opus)")

    def test_a_session_that_named_no_model_fits_everywhere(self):
        self.assertEqual(look([Lane("A", model="opus")], [worker("s1")]).release, [("A", "s1")])

    def test_a_later_lane_starts_when_the_first_has_no_session(self):
        found = look([Lane("A", model="opus"), Lane("B", model="haiku")], [worker("s1", model="haiku")], cap=1)
        self.assertEqual((found.release, found.wanting), ([("B", "s1")], []))


if __name__ == "__main__":
    unittest.main()
