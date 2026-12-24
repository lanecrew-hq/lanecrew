"""The demo plays a whole batch with real processes, so it doubles as the test of everything together."""

import unittest

from lanecrew import demo


class Demo(unittest.TestCase):
    def test_every_lane_lands_and_the_broken_pair_is_caught(self):
        said = []
        self.assertEqual(demo.run(say=said.append), 0, "\n".join(said))
        text = "\n".join(said)
        self.assertIn("4 of 4 lanes landed", text)
        self.assertRegex(text, r"queue: testing #\d #\d #\d ")
        self.assertIn("half of it is tested next", text)
        self.assertIn("the queue sent pull request", text)


if __name__ == "__main__":
    unittest.main()
