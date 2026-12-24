"""The documentation, the plugin and the guides say what the program does: names, defaults, commands, links."""

import argparse
import json
import re
import shlex
import tomllib
import unittest
from functools import lru_cache
from pathlib import Path

import lanecrew
from lanecrew import cli, config, hooks, plan
from lanecrew.config import Config

ROOT = Path(__file__).resolve().parent.parent
PAGES = [*ROOT.glob("*.md"), *(ROOT / "docs").glob("*.md")]
GUIDES = [*(ROOT / "src/lanecrew/guides").glob("*.md"), *(ROOT / "plugin").rglob("*.md")]


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


@lru_cache
def commands() -> dict[str, argparse.ArgumentParser]:
    parser = cli.build_parser()
    (subs,) = [action for action in parser._actions if isinstance(action, argparse._SubParsersAction)]
    return subs.choices


def options(name: str) -> set[str]:
    return {flag for action in commands()[name]._actions for flag in action.option_strings}


def mentioned(text: str) -> list[list[str]]:
    """Every `lane ...` command in a text, in code spans and in code blocks, as words."""
    fence = r"(?ms)^\s*```([a-z]*)[^\n]*\n(.*?)^\s*```"
    pieces = [span.replace("\\|", "|") for span in re.findall(r"`([^`\n]+)`", re.sub(fence, "", text))]
    for language, block in re.findall(fence, text):
        if language != "text":
            pieces += shell_lines(block) if language in ("", "sh") else block.splitlines()
    found = [re.match(r"(?s)(?:uvx --from \S+ )?(lane [a-z-].*)", piece.strip()) for piece in pieces]
    return [words(match.group(1)) for match in found if match]


def shell_lines(block: str):
    """The commands of a shell block. An open quote or a backslash carries one on to the next line."""
    command = ""
    for line in block.splitlines():
        command += line + "\n"
        try:
            shlex.split(command, comments=True)
        except ValueError:
            continue
        if not line.endswith("\\"):
            yield command
            command = ""


def words(command: str) -> list[str]:
    try:
        return shlex.split(command, comments=True)
    except ValueError:  # a quote without its partner
        return command.split()


class Documentation(unittest.TestCase):
    def test_every_setting_is_explained_with_its_default(self):
        text = read(ROOT / "docs/configuration.md")
        rows = dict(re.findall(r"(?m)^\| `([a-z_.]+)` \| `(.+?)` \|", text))
        for section, items in config.SETTINGS.items():
            for key, value in items.items():
                name = f"{section}.{key}" if section in ("launch", "notify") else key
                self.assertIn(name, rows, f"[{section}] {key} is not in docs/configuration.md")
                self.assertEqual(json.loads(rows[name]), value, f"the default of [{section}] {key}")

    def test_the_worker_guide_names_the_real_limit_for_a_review(self):
        limit = config.SETTINGS["pull_request"]["review_above_lines"]
        self.assertIn(f"more than {limit} lines", read(ROOT / "src/lanecrew/guides/worker.md"))

    def test_the_guide_to_the_setup_names_what_is_protected_already(self):
        text = " ".join(read(ROOT / "src/lanecrew/guides/setup.md").split())
        self.assertIn(", ".join(f'"{pattern}"' for pattern in config.SETTINGS["gate"]["protected"]), text)

    def test_every_key_of_the_plan_is_explained(self):
        text = read(ROOT / "docs/configuration.md")
        part = text[text.index("## The plan") : text.index("## Briefs")]
        named = set(re.findall(r"`([a-z]+)`", part))
        self.assertLessEqual((plan.PLAN_KEYS | plan.LANE_KEYS) - {"lane"}, named)

    def test_every_command_is_explained_with_its_options(self):
        text = read(ROOT / "docs/commands.md")
        for name in commands():
            rows = [line for line in text.splitlines() if f"`lane {name}" in line]
            self.assertTrue(rows, f"lane {name} is not in docs/commands.md")
            for flag in options(name) - {"-h", "--help", "--lane"}:
                self.assertTrue(any(flag in row for row in rows), f"lane {name} {flag} is not in docs/commands.md")

    def test_the_texts_name_only_commands_that_exist(self):
        seen = set()
        for path in [*PAGES, *GUIDES]:
            for words in mentioned(read(path)):
                name, rest = words[1], words[2:]
                where = f"{path.relative_to(ROOT).as_posix()}: {' '.join(words)}"
                if name in ("-h", "hook", "<command>"):
                    continue
                self.assertIn(name, commands(), where)
                seen.add(name)
                rest = rest[: rest.index("--")] if "--" in rest else rest
                for word in rest:
                    if re.match(r"--?[a-z]", word):
                        self.assertIn(word, options(name), where)
        self.assertGreater(len(seen), 30)  # the search itself works

    def test_guides_and_skills_that_are_named_exist(self):
        texts = [read(path) for path in [*PAGES, *GUIDES, *(ROOT / "src/lanecrew").glob("*.py")]]
        self.assertEqual({path.stem for path in (ROOT / "src/lanecrew/guides").glob("*.md")}, set(cli.GUIDES))
        self.assertLessEqual({name for text in texts for name in re.findall(r"lane guide ([a-z]+)", text)}, set(cli.GUIDES))
        skills = {path.parent.name for path in (ROOT / "plugin/skills").glob("*/SKILL.md")}
        self.assertEqual({name for text in texts for name in re.findall(r"/lanecrew:([a-z]+)", text)}, skills)

    def test_what_messages_tell_a_session_to_run_exists(self):
        for path in (ROOT / "src/lanecrew").glob("*.py"):
            for name in re.findall(r"`lane ([a-z]+)", read(path)):
                self.assertTrue(name in commands() or name == "hook", f"{path.name}: lane {name}")

    def test_links_lead_somewhere(self):
        for path in PAGES:
            text = re.sub(r"(?ms)^\s*```.*?^\s*```", "", read(path))
            for target in re.findall(r"\]\(([^)\s]+)\)", text):
                if target.startswith("http"):
                    continue
                name, _, anchor = target.partition("#")
                page = (path.parent / name).resolve() if name else path
                self.assertTrue(page.exists(), f"{path.name}: {target}")
                if anchor:
                    self.assertIn(anchor, anchors(read(page)), f"{path.name}: {target}")

    def test_the_example_is_a_batch_that_could_start(self):
        example = plan.parse(tomllib.loads(read(ROOT / "examples/plan.toml")))
        self.assertEqual(example.errors, ())
        self.assertGreater(len(example.lanes), 2)
        settings = config.merge({"project": {"state": "examples"}})
        self.assertEqual(plan.brief_problem(Config(ROOT, settings), "CSV"), "")
        for block in re.findall(r"(?s)```toml\n(.*?)```", read(ROOT / "docs/configuration.md")):
            values = tomllib.loads(block)
            if "lane" in values:
                self.assertEqual(plan.parse(values).errors, ())
            else:
                config.merge(values)


def anchors(text: str) -> set[str]:
    """The names that GitHub gives to the headings of a page."""
    text = re.sub(r"(?ms)^\s*```.*?^\s*```", "", text)
    return {re.sub(r"[^\w\- ]", "", line.lstrip("# ").strip().lower()).replace(" ", "-") for line in re.findall(r"(?m)^#+ .*$", text)}


class Plugin(unittest.TestCase):
    def test_every_hook_is_one_that_the_program_answers(self):
        data = json.loads(read(ROOT / "plugin/hooks/hooks.json"))
        named = set()
        for entries in data["hooks"].values():
            for hook in (hook for entry in entries for hook in entry["hooks"]):
                self.assertEqual((hook["command"], hook["args"][0]), ("lane", "hook"))
                named.add(hook["args"][1])
        self.assertEqual(named, set(hooks.HANDLERS))

    def test_versions_and_names_agree(self):
        manifest = json.loads(read(ROOT / "plugin/.claude-plugin/plugin.json"))
        market = json.loads(read(ROOT / ".claude-plugin/marketplace.json"))
        self.assertIn(f"## {lanecrew.__version__}", read(ROOT / "CHANGELOG.md"))
        (entry,) = market["plugins"]
        self.assertNotIn("version", manifest | entry)  # with one, `claude plugin update` finds nothing new until it changes
        self.assertEqual(entry["name"], manifest["name"])
        self.assertTrue((ROOT / entry["source"] / ".claude-plugin/plugin.json").is_file())

    def test_agents_that_the_guides_name_exist(self):
        there = {path.stem for path in (ROOT / "plugin/agents").glob("*.md")}
        named = {name for path in GUIDES for name in re.findall(r"`lanecrew:([a-z-]+)`", read(path))}
        self.assertEqual(named, there)
        for path in (ROOT / "plugin/agents").glob("*.md"):
            self.assertIn(f"\nname: {path.stem}\n", read(path))


if __name__ == "__main__":
    unittest.main()
