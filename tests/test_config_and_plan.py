"""Reading lanecrew.toml and plan.toml: defaults, and mistakes that are named instead of ignored."""

import tomllib
import unittest

from lanecrew import config
from lanecrew import plan as plans
from lanecrew.errors import LaneError
from lanecrew.plan import Lane, overlap, parse

from support import ProjectTest, git


class Settings(unittest.TestCase):
    def test_what_is_left_out_has_a_default(self):
        values = config.merge({"queue": {"max_batch": 1}})
        self.assertEqual((values["queue"]["max_batch"], values["queue"]["label"], values["gate"]["parallel"]), (1, "queue", 1))

    def test_every_mistake_is_named_at_once(self):
        with self.assertRaises(LaneError) as caught:
            config.merge({"gates": {}, "queue": {"mode": "gitlab", "max_batsh": 2, "checks": "tests"}, "gate": {"parallel": 0}})
        text = str(caught.exception)
        for words in ("[gates] (did you mean gate?)", "queue.max_batsh (did you mean max_batch?)", "queue.checks must be a list"):
            self.assertIn(words, text)
        self.assertIn("queue.mode must be one of: github, local, manual", text)
        self.assertIn("gate.parallel must be at least 1", text)

    def test_port_names_and_numbers(self):
        self.assertEqual(config.merge({"ports": {"names": ["PORT", "_api2"]}})["ports"], {"names": ["PORT", "_api2"], "first": 20000})
        for given, words in (
            ({"names": ["MY-PORT"]}, 'ports.names: "MY-PORT" cannot be the name of an environment variable'),
            ({"names": ["PORT", "PORT"]}, "ports.names has the same name twice"),
            ({"names": [f"P{number}" for number in range(11)]}, "ports.names must have at most 10 names"),
            ({"names": "PORT"}, "ports.names must be a list"),
            ({"first": 80}, "ports.first must be between 1024 and 65000"),
            ({"first": 65001}, "ports.first must be between 1024 and 65000"),
        ):
            with self.assertRaises(LaneError) as caught:
                config.merge({"ports": given})
            self.assertIn(words, str(caught.exception))

    def test_the_gate_command_may_be_a_line_or_a_list_of_words(self):
        for command in ("npm test", ["npm", "test"]):
            self.assertEqual(config.merge({"gate": {"command": command}})["gate"]["command"], command)


class Places(ProjectTest):
    def test_a_lane_reads_the_settings_of_the_main_checkout(self):
        app = self.app()
        app.repo.add_worktree("A")
        inside = app.repo.worktree("A") / "facts"
        (app.repo.worktree("A") / "lanecrew.toml").write_text('[gate]\ncommand = "true"\n', encoding="utf-8")
        self.assertEqual(config.find_root(inside), self.root)
        self.assertNotEqual(config.load(config.find_root(inside)).gate.command, "true")

    def test_git_ignores_the_state_folder(self):
        self.app()
        self.assertEqual(git("status", "--porcelain", cwd=self.root), "")


class Plans(unittest.TestCase):
    def errors(self, text):
        return "\n".join(parse(tomllib.loads(text)).errors)

    def test_a_good_plan(self):
        plan = parse(tomllib.loads('name = "x"\n[[lane]]\nid = "A"\n[[lane]]\nid = "B"\ndeps = ["A"]\nowns = ["src/**"]'))
        self.assertEqual((plan.errors, plan.cap, plan.lane("B").deps), ((), 3, ("A",)))

    def test_mistakes_are_named(self):
        text = self.errors('name = "x y"\ncap = 0\ngaol = "?"\n[[lane]]\nid = "A"\ndep = ["B"]\n[[lane]]\nid = "a"\ndeps = ["C"]')
        for words in ("name must be", "cap must be", "unknown setting gaol", "A: unknown setting dep", "a is listed twice"):
            self.assertIn(words, text)
        self.assertIn("a: depends on C, which is not in the plan", text)

    def test_a_circle_is_found(self):
        lanes = "".join(f'[[lane]]\nid = "{a}"\ndeps = ["{b}"]\n' for a, b in (("A", "B"), ("B", "C"), ("C", "A")))
        self.assertIn("in a circle: A -> B -> C -> A", self.errors('name = "x"\n' + lanes))

    def test_an_id_that_git_would_not_take_as_a_branch(self):
        for bad in ("a b", "../x", "x.lock", "-x", "a..b", ""):
            self.assertIn("needs an id", self.errors(f'name = "x"\n[[lane]]\nid = "{bad}"'), bad)


class Overlaps(unittest.TestCase):
    def test_paths(self):
        for a, b, expected in (
            ("src/api/**", "src/api/users.py", True),
            ("src/api/**", "src/web/**", False),
            ("src/api", "src/api2", False),
            ("src/*.py", "src/deep/file.txt", True),  # it errs towards yes
            ("**/*.md", "docs/a.md", True),
            ("Docs/A.md", "docs\\a.md", True),
            ("./docs/", "docs/a.md", True),
        ):
            self.assertEqual((overlap(a, b), overlap(b, a)), (expected, expected), (a, b))

    def test_names_that_are_not_paths_match_only_themselves(self):
        self.assertTrue(overlap("db:migrations", "db:migrations"))
        self.assertFalse(overlap("db:migrations", "db:seeds"))
        self.assertFalse(overlap("db:migrations", "**"))

    def test_a_lane_does_not_clash_with_itself(self):
        lane = Lane("A", owns=("src/**",))
        self.assertIsNone(plans.clash(lane, [lane]))


class Briefs(ProjectTest):
    def test_a_brief_needs_criteria(self):
        app = self.plan("A", start=False)
        self.assertEqual(plans.brief_problem(app.cfg, "A"), "")
        for text in ("# Work\nDo it.", "## Acceptance criteria\n\nIt works.\n\n## Other\n- a list elsewhere"):
            self.brief("A", text)
            self.assertIn("Acceptance criteria", plans.brief_problem(app.cfg, "A"))
        self.brief("A", "### Acceptance criteria (from the ticket)\n1. It works.")
        self.assertEqual(plans.brief_problem(app.cfg, "A"), "")
        self.assertEqual(plans.brief_problem(app.cfg, "B"), "is missing")

    def test_every_criterion_is_found(self):
        text = """\
# Acceptance tests that take less time

## Where to look
- not one of them

## Acceptance criteria

The command line:

- [ ] one
      in two lines
  - with a detail

  and a paragraph
- two
  ```sh
  # no heading
  - no entry
  ```

### Errors

  1. three
  2. four

The page:
+ five

```
- no entry
```
* six

## Not part of it
- not one of them

## More acceptance criteria
- seven
"""
        app = self.plan("A", start=False)
        for encoding in ("utf-8", "utf-8-sig", "utf-16"):
            for ends in ("\n", "\r\n"):
                app.cfg.path("briefs", "A.md").write_bytes(text.replace("\n", ends).encode(encoding))
                found = plans.criteria(app.cfg, "A")
                self.assertEqual([entry.split()[0] for entry in found], ["one", "two", "three", "four", "five", "six", "seven"])
                self.assertEqual(found[0], "one\n      in two lines\n  - with a detail\n  and a paragraph")
                self.assertEqual(found[1], "two\n  ```sh\n  # no heading\n  - no entry\n  ```")
        self.brief("A", text[text.index("## Acceptance criteria") :])  # the heading may be the very first line
        self.assertEqual(len(plans.criteria(app.cfg, "A")), 7)

    def test_files_from_windows_powershell(self):
        app = self.plan("A", start=False)
        for path in (app.cfg.path("plan.toml"), self.root / "lanecrew.toml"):
            text = path.read_text(encoding="utf-8")
            for encoding in ("utf-8-sig", "utf-16"):
                path.write_text(text, encoding=encoding)
                self.assertEqual([lane.id for lane in self.app().plan().lanes], ["A"])
            path.write_bytes(text.encode() + b"# caf\xe9\n")
            with self.assertRaisesRegex(LaneError, "cannot be read"):
                self.app().plan()
            path.write_text(text, encoding="utf-8")

    def test_doubts_about_a_plan_are_listed(self):
        owns = ["src/**"]
        app = self.plan({"id": "A", "owns": owns}, {"id": "B", "owns": owns}, {"id": "C", "owns": owns, "deps": ["A"]}, "D", start=False)
        text = "\n".join(plans.warnings(app.cfg, app.plan()))
        self.assertIn("A and B both own src/**", text)
        self.assertNotIn("A and C", text)  # C waits for A anyway
        self.assertIn("D owns no files", text)
        self.assertIn("no goal and measure", text)


if __name__ == "__main__":
    unittest.main()
