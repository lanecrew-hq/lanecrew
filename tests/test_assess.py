"""`lane assess`: is a project ready for several lanes? Tried on small projects that are, and on some that are not."""

import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from lanecrew import assess, jobs, project
from lanecrew.app import App
from lanecrew.errors import LaneError

from support import CommandTest, git

# The gate of these projects: it uses the code, and meets the other copy when there are two.
GATE = """\
import os, pathlib, sys, time
sys.path.insert(0, os.environ.get("CODE", "."))
import shop
assert shop.price() == 3

me, there = os.environ["LANECREW_LANE"], pathlib.Path("..")
if not me.endswith("-1"):
    (there / f"here-{me}").touch()
    begun = time.monotonic()
    while len(list(there.glob("here-*"))) < 2:
        assert time.monotonic() - begun < 100, "the other copy never came"
        time.sleep(0.05)
print(me, "has port", os.environ.get("PORT"))
"""


class Assess(CommandTest):
    settings = '[ports]\nnames = ["PORT"]\n'

    def setUp(self):
        super().setUp()
        self.commit({"shop.py": "def price():\n    return 3\n", "tests/gate.py": GATE, ".gitignore": ".env\n__pycache__/\n"})
        self.gate = f'"{sys.executable}" tests/gate.py'
        self.said = []

    def commit(self, files):
        for name, text in files.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text, encoding="utf-8", newline="\n")
        git("add", ".", cwd=self.root)
        git("commit", "--quiet", "-m", "more", cwd=self.root)

    def assess(self, code, gate="", setup=None):
        """Run it, and see that it leaves nothing behind. Returns what it said."""
        before = git("status", "--porcelain", "--branch", cwd=self.root), git("branch", "--list", cwd=self.root)
        got = assess.run(self.root, setup, gate or self.gate, self.said.append)
        text = "\n".join(self.said)
        self.assertEqual(got, code, text)
        self.assertEqual(before, (git("status", "--porcelain", "--branch", cwd=self.root), git("branch", "--list", cwd=self.root)))
        self.assert_no_copies()
        return text

    def assert_no_copies(self):
        self.assertEqual(list((self.root / ".lanecrew" / "worktrees").glob(".assess-*")), [])
        self.assertEqual(len(git("worktree", "list", cwd=self.root).splitlines()), 1)

    def test_a_project_that_is_ready(self):
        text = self.assess(0)
        for words in (
            "ok   The gate command: passed in",
            "The gate command notices mistakes: after 2 files of the copy (check.py, shop.py) had been broken on purpose, it failed",
            "ok   Both pass.",  # each of the two has waited for the other one, so they ran at the same time
            "Ready for several lanes.",
        ):
            self.assertIn(words, text)
        logs = "".join(path.read_text(encoding="utf-8") for path in (self.root / ".lanecrew" / "logs").glob("assess-*-gate-*"))
        numbers = {line.split()[-1] for line in logs.splitlines() if " has port " in line}
        self.assertEqual(len(numbers), 3, logs)

    def test_what_only_your_own_folder_has(self):
        """The most common reason. The file is named, and what is in it is not shown."""
        (self.root / ".env").write_text("KEY=very-secret", encoding="utf-8")
        copy = "import shutil; shutil.copy('../../../.env', '.env')"
        self.commit({"tests/gate.py": f"open('.env').close()\n{GATE}", "prepare.py": copy})
        text = self.assess(1)
        for words in ("FIX  The gate command: failed with exit code 1", "Git ignores these: .env.", "Not tried", "1 thing to fix"):
            self.assertIn(words, text)
        self.assertNotIn("very-secret", text)
        self.said.clear()
        self.assertIn("ok   The setup command: passed", self.assess(0, setup=f'"{sys.executable}" prepare.py'))

    def test_a_gate_that_tests_your_own_folder(self):
        """As with `pip install -e` in an environment that all copies share: every lane is green, whatever it has broken."""
        with mock.patch.dict(os.environ, {"CODE": str(self.root)}):
            text = self.assess(1)
        self.assertIn("FIX  The gate command does not notice mistakes: 2 files of the copy (check.py, shop.py) had been broken", text)
        self.assertIn("ok   Both pass.", text)

    def test_two_that_get_in_each_others_way(self):
        self.commit({"tests/gate.py": GATE + "assert not me.endswith('-3'), 'the database is locked'\n"})
        text = self.assess(1)
        for words in ("FIX  Copy 2, the gate command: failed", "the database is locked", "leave [gate] parallel at 1"):
            self.assertIn(words, text)
        self.assertNotIn("Copy 1", text)

    def test_commands_that_leave_something_behind(self):
        self.commit({"prepare.py": "open('shared.txt', 'a').write('x')", "tests/gate.py": GATE + "open('report.xml', 'w')\n"})
        text = self.assess(1, setup=f'"{sys.executable}" prepare.py')
        self.assertIn("FIX  The setup command changes files that Git tracks: shared.txt.", text)
        self.assertIn("FIX  The gate command leaves files that Git does not ignore: report.xml.", text)
        self.assertIn("2 things to fix", text)

    def test_which_files_are_broken(self):
        code = ["app.py", "web/page.tsx", "cmd/main.go", "e.js"]  # gate.js ends like the last one, and is another file
        kept = ["README.md", "tests/test_app.py", "web/page.test.tsx", "conftest.py", "vite.config.ts", ".storybook/main.ts", "gate.js"]
        self.commit({name: "as it was" for name in code + kept})
        app = App(self.root, "")
        self.addCleanup(app.close)
        app.cfg.gate.command = "node gate.js"
        self.assertEqual(sorted(assess._break(app, self.root)), sorted([*code, "check.py", "shop.py"]))
        self.assertEqual({(self.root / name).read_text(encoding="utf-8") for name in kept}, {"as it was"})
        self.assertIn("raise RuntimeError", (self.root / "app.py").read_text(encoding="utf-8"))

    def test_before_lane_init(self):
        (self.root / "lanecrew.toml").unlink()
        self.commit({"pyproject.toml": ""})
        with mock.patch.object(jobs, "run", return_value=jobs.Result(0, 1, Path("x.log"), "")) as ran:
            self.assertEqual(assess.run(self.root, say=self.said.append), 1)  # everything passes, also with broken code
        self.assertEqual({call.args[1] for call in ran.call_args_list}, {"python -m pytest"})
        self.assertIn("Both are guesses", "\n".join(self.said))
        self.assertFalse((self.root / "lanecrew.toml").exists())
        self.assertFalse((self.root / ".git" / "hooks" / "pre-push").exists())
        git("rm", "--quiet", "pyproject.toml", cwd=self.root)
        with self.assertRaisesRegex(LaneError, "how this project is tested.*--gate"):
            assess.run(self.root, say=self.said.append)

    def test_what_github_would_need(self):
        text = (self.root / "lanecrew.toml").read_text(encoding="utf-8").replace('"local"', '"github"')
        (self.root / "lanecrew.toml").write_text(text, encoding="utf-8")
        with mock.patch.object(project, "check_github", return_value=[("fix", "No workflow runs on queue branches")]):
            self.assertIn("On GitHub:\nFIX  No workflow runs on queue branches", self.assess(1))

    def test_not_during_a_batch(self):
        self.plan("A")
        self.assertIn("A batch is running", self.lane("assess", code=2))

    def test_stopping_it_leaves_nothing(self):
        """Also what a killed one has left is gone afterwards."""
        old = self.root / ".lanecrew" / "worktrees" / ".assess-0a1b2c-2"
        git("worktree", "add", "--quiet", "--detach", str(old), cwd=self.root)
        (old / "more.txt").write_text("x", encoding="utf-8")
        git("worktree", "lock", str(old), cwd=self.root)  # as Git leaves it when it is killed in the middle
        self.commit({"tests/gate.py": "import time; time.sleep(600)"})
        begun = time.monotonic()
        with mock.patch.object(assess, "wait", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            assess.run(self.root, None, self.gate, self.said.append)
        self.assertLess(time.monotonic() - begun, 120)
        self.assert_no_copies()

    def test_a_folder_that_is_no_copy_of_it_is_left_alone(self):
        """The copies may go into a folder of yours, and two projects may share one."""
        path, copies = self.root / "lanecrew.toml", self.root.parent / "copies"
        path.write_text(path.read_text(encoding="utf-8") + '[project]\nworktrees = "../copies"\n', encoding="utf-8")
        for name in (".assess-1", ".assess-2", ".assess-3"):
            (copies / name).mkdir(parents=True)
            (copies / name / "mine.txt").write_text("x", encoding="utf-8")
        self.assess(0)
        self.assertEqual(sorted(path.name for path in copies.glob(".assess-*")), [".assess-1", ".assess-2", ".assess-3"])
        self.assertEqual(len(list(copies.glob("*/mine.txt"))), 3)


class WithRemote(CommandTest):
    remote = True

    def test_lanes_start_from_what_the_remote_has(self):
        git("commit", "--quiet", "--allow-empty", "-m", "only here", cwd=self.root)
        there = git("rev-parse", "origin/main", cwd=self.root)[:10]
        self.said = self.lane("assess", session="")
        self.assertIn(f"origin/main at {there}", self.said)
        self.assertIn("note main is 1 commit ahead of origin", self.said)


class ThePath(unittest.TestCase):
    def test_the_python_of_uvx_is_left_out(self):
        own, other = str(Path(sys.executable).parent), str(Path(sys.executable).parent / "other")
        for prefix, active, expected in (("tool", "", {"PATH": other}), ("tool", "yes", {}), (sys.base_prefix, "", {})):
            env = {"PATH": os.pathsep.join([own, other]), "VIRTUAL_ENV": active}
            with mock.patch.dict(os.environ, env), mock.patch.object(sys, "prefix", prefix):
                self.assertEqual(assess._path(), expected)


if __name__ == "__main__":
    unittest.main()
