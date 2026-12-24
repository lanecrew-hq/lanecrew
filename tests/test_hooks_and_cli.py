"""The hooks, and the `lane` command from the outside: words in, text and exit codes out."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lanecrew import cli, config, hooks, inbox, jobs, lanes, orchestrator, project
from lanecrew.errors import NOT_YOURS, NOTHING_YET, REFUSED

from support import BODY, CommandTest, ProjectTest, git


class Refusals(unittest.TestCase):
    def test_ways_around_the_queue(self):
        for command in (
            "gh pr merge 12 --squash",
            "cd sub && gh pr merge 12",
            "GH_TOKEN=x gh pr merge",
            "gh.exe pr merge 3",
            "gh api -X PUT repos/o/r/pulls/12/merge",
            "gh api graphql -f query='mutation { mergePullRequest(input: {}) { clientMutationId } }'",
            "git push origin main",
            "git push origin HEAD:main",
            "git push origin +lane/A:refs/heads/main",
            "git -C ../x push --force origin main",
            "git push --all origin",
            "git push --no-verify",
            "echo ok; git push origin main",
            'bash -c "git push origin main"',
            "gh pr edit 3 --add-label queue",
            "gh pr edit 3 --add-label=queue",
            "gh pr edit 3 --add-label bug,Queue",
            "gh pr create --title x -l queue",
            "gh -R o/r pr merge 12",
            "gh pr --repo o/r merge 12",
            "gh api repos/o/r/pulls/12/merge --method=put -f merge_method=squash",
            "gh api -XPUT /repos/o/r/pulls/12/merge",
            "git status\ngit push origin main",
            "lane run -- gh pr merge 12",
            "cd web && lane serve --lane A -- git push origin main",
        ):
            self.assertTrue(hooks.refusal(command, "main", "queue"), command)

    def test_ordinary_commands(self):
        for command in (
            "git push -u origin lane/A",
            "git push",
            "git push origin lane/main-menu",
            "git commit -m 'gh pr merge is not allowed'",
            "echo 'git push origin main'",
            "gh pr view 12",
            "gh pr edit 3 --add-label bug",
            "gh api repos/o/r/pulls/12",
            "gh api repos/o/r/pulls/12/merge",  # asks whether it is merged
            "gh pr create --title 'the merge queue' --body queue",
            "gh -R o/r pr view 12",
            "git push --dry-run origin main",
            "git push -n --all",
            "git log main..HEAD",
            "lane run -- npm test",
            "lane tell A --",
            "it's a line with a lonely quote",
            "",
        ):
            self.assertEqual(hooks.refusal(command, "main", "queue"), "", command)


class Workflows(unittest.TestCase):
    def test_which_ones_run_on_a_queue_branch(self):
        """Without a YAML reader, because lanecrew needs nothing but Python."""
        main = "on:\n  push:\n    branches: "
        for text, expected in (
            ("on: push", True),
            ("on: [push, pull_request]", True),
            ("on:\n- pull_request\n- push\njobs:\n", True),
            ("on:\n  push:\n  pull_request:\n    branches: [main]\n", True),
            (main + "[main, 'queue/**']", True),
            (main + "\n    - main\n    - queue/**\njobs:\n", True),
            (main + "['**']", True),
            ('"on": {push: {branches: ["queue/**"]}}', True),
            ("on:\r\n  push:\r\n    branches: [main, 'queue/**']\r\n", True),
            ("on:\n  push:\n    branches-ignore: [main]", True),
            ("on:\n  push:\n    paths: [src/**]", True),
            (main + "[main]  # and queue/**\n  pull_request:\n", False),
            (main + "['release/**']\njobs:\n  a:\n    if: startsWith(github.ref, 'refs/heads/queue/')", False),
            ("on:\n  push:\n    branches-ignore: ['queue/**']", False),
            ("on:\n  push:\n    tags: ['v*']", False),
            ("# queue/** comes later\non: pull_request\njobs:\n  a:\n    steps:\n    - run: git push\n", False),
            ("jobs:\n", False),
        ):
            self.assertEqual(project.runs_on_queue(text), expected, text)


class Hooks(ProjectTest):
    def bash(self, command):
        return {"tool_name": "Bash", "tool_input": {"command": command}}

    def test_the_guard_only_looks_at_sessions_of_the_batch(self):
        self.plan("A")
        app, _ = self.take("A", "s1")
        self.assertIsNone(hooks.guard(app, "someone", self.bash("gh pr merge 1")))
        self.assertIsNone(hooks.guard(app, "s1", self.bash("gh pr view 1")))
        for data in (self.bash("gh pr merge 1"), {"tool_name": "mcp__github__merge_pull_request", "tool_input": {}}):
            answer = hooks.guard(app, "s1", data)["hookSpecificOutput"]
            self.assertEqual((answer["hookEventName"], answer["permissionDecision"]), ("PreToolUse", "deny"))
            self.assertIn("`lane queue`", answer["permissionDecisionReason"])

    def test_after_a_tool_call_the_session_is_alive_and_hears_its_messages(self):
        self.plan("A")
        app, _ = self.take("A", "s1")
        self.assertIsNone(hooks.post_tool(app, "s1", {}))
        self.assertTrue(jobs.beat_file(app.cfg, "s1").exists())
        inbox.tell(app.store, "A", "use the new API")
        answer = hooks.post_tool(app, "s1", {})["hookSpecificOutput"]
        self.assertEqual((answer["hookEventName"], "use the new API" in answer["additionalContext"]), ("PostToolUse", True))
        self.assertIsNone(hooks.post_tool(app, "s1", {}))

    def test_a_message_is_not_swallowed_by_a_subagent(self):
        self.plan("A")
        app, _ = self.take("A", "s1")
        hooks.post_tool(app, "s1", {})
        inbox.tell(app.store, "A", "use the new API")
        self.assertIsNone(hooks.post_tool(app, "s1", {"agent_id": "a1"}))
        with contextlib.redirect_stdout(io.StringIO()) as said:
            cli._pass_on_messages(app)  # a `lane` command of the subagent looks like one of the session
        self.assertEqual(said.getvalue(), "")
        self.assertIn("use the new API", str(hooks.post_tool(app, "s1", {})))

    def test_a_session_that_waits_for_a_permission_is_reported(self):
        self.plan("A")
        app, _ = self.take("A", "s1")
        asked = {"notification_type": "permission_prompt", "message": "Claude needs your permission to use Bash"}
        hooks.notification(app, "s1", {**asked, "notification_type": "idle_prompt"})
        hooks.notification(app, "someone", asked)
        self.assertEqual(inbox.pending(app.store), [])
        for _ in range(2):
            hooks.notification(app, "s1", asked)
        (event,) = inbox.pending(app.store)
        self.assertIn("A: its session s1 waits for a permission", event["text"])
        self.assertEqual((event["urgent"], "to use Bash" in event["text"]), (1, True))

    def test_a_session_with_a_lane_does_not_just_stop(self):
        boss = self.plan("A")
        app, held = self.take("A", "s1")
        self.assertIn("You still hold lane A", hooks.stop(app, "s1", {})["reason"])
        self.assertIsNone(hooks.stop(app, "s1", {"stop_hook_active": True}))
        self.assertIsNone(hooks.stop(app, "s1", {"background_tasks": [{"id": "1", "status": "running"}]}))
        self.assertIsNotNone(hooks.stop(app, "s1", {"background_tasks": [{"id": "1", "status": "completed"}]}))
        its_app = {"id": "1", "type": "shell", "status": "running", "command": "cd web && lane serve -- npm run dev"}
        self.assertIsNotNone(hooks.stop(app, "s1", {"background_tasks": [its_app]}))  # it runs for ever, and wakes nobody
        self.assertIsNone(hooks.stop(app, "s1", {"background_tasks": [its_app, {"id": "2", "status": "running"}]}))
        self.assertIsNone(hooks.stop(app, "someone", {}))
        self.assertIn("lane inbox --wait", hooks.stop(boss, "boss", {})["reason"])
        lanes.end(app.store, held, lanes.QUEUED, "pull request #1")
        self.assertIn("Start `lane work`", hooks.stop(app, "s1", {})["reason"])
        lanes.landed(app.store, "A", "abc", "")
        self.assertIsNone(hooks.stop(app, "s1", {}))

    def test_after_a_compaction_the_session_hears_where_it_stands(self):
        boss = self.plan("A")
        app, _ = self.take("A", "s1")
        text = hooks.session_start(app, "s1", {})["hookSpecificOutput"]["additionalContext"]
        self.assertIn("You hold A", text)
        self.assertIn("lane guide worker", text)
        self.assertIn("You are the orchestrator", hooks.session_start(boss, "boss", {})["hookSpecificOutput"]["additionalContext"])
        self.assertIsNone(hooks.session_start(app, "someone", {}))

    def test_the_process_that_claude_code_starts(self):
        self.plan("A")
        self.take("A", "s1")
        data = {"session_id": "s1", "cwd": str(self.root / "facts"), **self.bash("git push origin main")}
        for given, expected in ((json.dumps(data), "deny"), ("not json", ""), ("{}", "")):
            command = [sys.executable, "-m", "lanecrew", "hook", "guard"]
            done = subprocess.run(command, input=given, capture_output=True, text=True, cwd=self.root)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn(expected, done.stdout)

    def test_a_project_without_lanecrew_is_left_alone(self):
        (self.root / "lanecrew.toml").unlink()
        self.assertIsNone(hooks._app(self.root))
        self.assertIsNone(hooks._app(self.root.parent))

    def test_git_refuses_a_push_to_main_from_a_session(self):
        self.plan("A")
        self.take("A", "s1")
        line = "refs/heads/lane/A 1111 refs/heads/{} 2222\n"
        with contextlib.chdir(self.root), contextlib.redirect_stderr(io.StringIO()) as said:
            with mock.patch.dict(os.environ, {"LANECREW_SESSION": "s1"}):
                self.assertEqual(hooks.pre_push(line.format("lane/A")), 0)
                self.assertEqual(hooks.pre_push(line.format("lane/A") + line.format("main")), 1)
                with mock.patch.dict(os.environ, {"LANECREW_LANDING": "1"}):
                    self.assertEqual(hooks.pre_push(line.format("main")), 0)
            with mock.patch.dict(os.environ, {"LANECREW_SESSION": "", "CLAUDE_CODE_SESSION_ID": ""}):
                self.assertEqual(hooks.pre_push(line.format("main")), 0)  # a person decides for themself
        self.assertIn("only the merge queue lands work on main", said.getvalue())


class CommandLine(CommandTest):
    def write_plan(self, text):
        app = self.app()
        app.cfg.path("plan.toml").write_text(text, encoding="utf-8")
        app.cfg.path("briefs").mkdir(exist_ok=True)

    def test_a_small_batch_from_check_to_close(self):
        self.assertIn("There is no plan yet", self.lane("start", code=REFUSED))
        self.write_plan('name = "one"\ngoal = "Facts"\nmeasure = "count them"\n[[lane]]\nid = "A"\ntitle = "Facts"\nowns = ["facts/**"]')
        self.assertIn("its brief is missing", self.lane("check"))
        self.brief("A")
        self.assertIn("A  needs a session", self.lane("check"))
        self.assertIn("`lane orchestrate` makes this session one", self.lane("mq", "pause", code=REFUSED))
        self.lane("mq", "pause", "--why", "the release is on Monday", session="")  # a person in a terminal may always do it
        text = self.lane("start")
        self.assertIn("Batch one is running: 1 lane,", text)
        self.assertIn("lane guide worker", text)
        self.assertIn("No conductor is running", text)
        self.assertIn("The merge queue is still paused: the release is on Monday.", text)
        self.lane("mq", "resume")
        self.assertIn("is running already", self.lane("start", code=REFUSED))

        self.assertIn("A is offered to this session", self.lane("work", session="s1"))
        self.assertIn("You hold A now", self.lane("claim", session="s1"))
        self.assertIn("for the orchestrator to decide", self.lane("cap", "9", session="s1", code=NOT_YOURS))
        self.lane("tell", "A", "be quick")
        self.assertIn("Message for A: be quick", self.lane("next", session="s1"))
        self.lane("ask", "Which facts?\n\nThere are two kinds.", session="s1")
        self.lane("answer", "1", "The first kind.\nNot more than ten.")
        self.assertIn("Your question 1 (Which facts?) is answered: The first kind.\n", self.lane("next", session="s1"))
        self.write(self.app("s1"), "A", {"facts/a.txt": "2\n"})
        self.assertRegex(
            self.lane("gate", session="s1"), r'^The gate \(.*check\.py\): passed in \d+ s, and ended with "total is 3"\. Log: '
        )
        body = BODY.replace("nothing.", "\n- Speed: it is slow\n- a typo")
        self.lane("pr", "--title", "Facts", "--body-file", "-", session="s1", stdin=body)
        self.assertIn("A is in the queue as pull request #1", self.lane("queue", session="s1"))
        self.assertIn("has ended (queued)", self.lane("gate", session="s1", code=NOT_YOURS))
        self.assertIn("#1 Facts", self.lane("mq"))

        self.queue_all()
        self.assertIn("A landed as", self.lane("work", session="s1"))
        self.assertIn("Every lane is done. Measure what the plan promised: count them\n", self.lane("inbox"))
        self.assertIn("1 event handled", self.lane("ack"))
        self.assertIn("Nothing needs you now", self.lane("inbox"))
        self.assertIn("First measure what the plan promised (count them)", self.lane("close", code=REFUSED))
        text = self.lane("close", "--measured", "two files")
        self.assertIn("A: worktree and branch removed", text)
        (summary,) = (self.root / ".lanecrew" / "archive").glob("*-one/summary.md")
        asked = "- A: Which facts?\n\n  There are two kinds.\n  - The first kind.\n    Not more than ten.\n"
        noticed = "- A:\n  - Speed: it is slow\n  - a typo\n"
        for words in ("# Batch one", "- Result: two files", "| A | Facts | done | #1 | 1 | 0 |", asked, noticed):
            self.assertIn(words, summary.read_text(encoding="utf-8"))
        self.assertTrue((summary.parent / "state.db").exists() and (summary.parent / "briefs" / "A.md").exists())
        self.assertIn("No batch is running", self.lane("status"))
        self.assertIn("No batch is running", self.lane("inbox", "--wait", code=REFUSED))
        self.assertIn(f"Its log: {(summary.parent / 'log.txt').as_posix()}", self.lane("log"))
        self.assertIn("A: done: landed as", (summary.parent / "log.txt").read_text(encoding="utf-8"))

    def queue_all(self):
        app = self.app()
        queue = self.queue(app)
        while queue.step():
            pass
        app.advance()

    def test_a_checkpoint_comes_back_after_a_repair(self):
        one = 'name = "two"\n[[lane]]\nid = "A"\ntitle = "Facts"\nowns = ["facts/**"]\n'
        two = '[[lane]]\nid = "B"\nowns = ["b.txt"]\ncheckpoint = "look"\n'
        self.write_plan(one + two + 'deps = ["A"]')
        self.brief("A")
        self.brief("B")
        self.assertIn("B  after A, then checkpoint look", self.lane("check"))
        self.lane("start")
        self.deliver("A", {"facts/a.txt": "2\n"})
        self.assertIn("Changed: facts/a.txt", self.lane("show", "A"))
        self.queue_all()
        text = self.lane("inbox")
        for words in (
            "Checkpoint look: B can start",
            "lane show A    (#1, landed as",
            "Landed since the last time:\n  A (#1), noticed: nothing",
        ):
            self.assertIn(words, text)
        self.assertNotIn("Landed since", self.lane("inbox"))
        text = self.lane("show", "A")
        for words in ("A: Facts\ndone: pull request #1 landed as", "briefs/A.md\n", "Changed: facts/a.txt\n", f"#1: Work of A\n\n{BODY}"):
            self.assertIn(words, text)

        repair = '[[lane]]\nid = "R"\nowns = ["facts/**"]\n'
        self.write_plan(one + repair + two + 'deps = ["A", "R"]')
        self.brief("R")
        self.app().advance()
        self.assertIn("Nothing needs you now", self.lane("inbox"))
        self.deliver("R", {"facts/a.txt": "3\n"})
        self.queue_all()
        self.assertIn("Event 2, ", self.lane("inbox"))
        self.assertIn("Event 2 is handled with that", self.lane("pass", "look", "both are right"))
        self.assertIn("0 events handled. 1 event had been handled already.", self.lane("ack", "2"))
        self.lane("close", "--force")
        (summary,) = (self.root / ".lanecrew" / "archive").glob("*-two/summary.md")
        text = summary.read_text(encoding="utf-8")
        self.assertIn("## Checkpoints\n\n- look: both are right\n", text)
        self.assertNotIn("## Noticed", text)

    def test_the_orchestrators_levers(self):
        self.write_plan('name = "two"\ncap = 1\n[[lane]]\nid = "A"\n[[lane]]\nid = "B"\ncheckpoint = "api"')
        self.brief("A")
        self.brief("B")
        self.lane("start")
        self.lane("hold", "all", "lunch")
        lanes.register(self.app().store, "s1", model="sonnet")
        self.app().advance()
        self.assertIn("the whole batch is held: lunch", self.lane("status"))
        self.assertIn("1 session waiting for a lane (1 sonnet).", self.lane("status"))
        self.lane("unhold", "all")
        self.assertEqual(self.state("A"), lanes.RELEASED)
        self.lane("claim", session="s1")
        self.assertIn("checkpoint api has not been passed", self.lane("status"))
        self.assertIn("No lane in the plan has the checkpoint web", self.lane("pass", "web", "x", code=REFUSED))
        self.lane("pass", "api", "the types are right")
        self.assertIn("every place is taken", self.lane("status"))
        self.lane("cap", "2")
        self.assertIn("needs a session", self.lane("status"))

        self.assertIn("Put it to the person in charge", self.lane("ask", "Which name?"))
        self.assertIn("Nothing yet", self.lane("inbox", "--wait", "--for", "0.001", code=NOTHING_YET))  # it knows that one
        self.assertIn("Question 1 from the orchestrator", self.lane("inbox"))
        self.lane("answer", "1", "lanecrew")
        self.assertIn("holds no lane", self.lane("ask", "What now?", session="s9", code=REFUSED))
        self.assertIn("Question 2 is sent", self.lane("ask", "Blue?", "--option", "yes", "--option", "no", "--pause", session="s1"))
        self.assertEqual(self.state("A"), lanes.PAUSED)
        self.assertIn("option 2: no", self.lane("inbox"))
        self.assertIn("goes on now", self.lane("answer", "2", "yes"))
        self.assertEqual(self.state("A"), lanes.RESUME)
        data = json.loads(self.lane("status", "--json"))
        self.assertEqual((data["cap"], [lane["id"] for lane in data["lanes"]], data["questions"]), (2, ["A", "B"], []))
        self.assertIn("A: resume:", self.lane("log", "A"))
        self.lane("tell", "A", "first line\nsecond line")
        self.assertIn("A: message: first line [...]\n", self.lane("log"))
        self.assertRegex(self.lane("log", "A"), "A: message: first line\n +second line\n")
        self.assertIn("These lanes have not landed: A, B", self.lane("close", code=REFUSED))
        self.lane("close", "--force")

    def test_the_merge_queue_by_hand(self):
        self.plan("A", "B")
        self.deliver("A", {"facts/a.txt": "20\n"})
        self.deliver("B", {"facts/b.txt": "2\n"})
        self.assertIn("for the orchestrator to decide", self.lane("mq", "first", "2", session="s1", code=NOT_YOURS))
        self.assertIn("lane mq first <number>", self.lane("mq", "first", code=REFUSED))
        self.assertIn("There is no open pull request #9", self.lane("mq", "add", "9", code=REFUSED))
        self.assertIn("#2 is tested next, by itself", self.lane("mq", "first", "2"))
        app = self.app()
        queue = self.queue(app)
        queue.step()
        self.assertIn("Testing #2 on queue/", self.lane("mq"))
        self.run_queue(queue)
        self.assertEqual((self.state("A"), self.state("B")), (lanes.RESUME, lanes.DONE))

        app.store.run("UPDATE batches SET state = 'testing', probe = 'abc' WHERE id = 2")
        self.assertIn("Testing main by itself on queue/", self.lane("mq"))
        self.assertIn("It failed, so main is tested by itself now", self.lane("status"))
        app.store.run("UPDATE batches SET state = 'dropped' WHERE id = 2")
        queue.pause("main does not accept the tested commit")
        self.assertIn("Paused: main does not accept the tested commit", self.lane("mq"))
        self.assertIn("lane mq resume", self.lane("inbox"))
        self.lane("mq", "resume")
        self.assertIn("Nothing needs you now", self.lane("inbox"))
        head = app.repo.rev("lane/A")[:10]
        self.assertIn(f"The last commit of #1 is {head}", self.lane("mq", "add", "1", "--commit", "abc1234", code=REFUSED))
        self.assertIn(f"#1 is queued with {head} as its last commit", self.lane("mq", "add", "1"))
        self.assertIn("that goes back to work", self.lane("mq", "drop", "1", "--why", "not yet"))

    def test_a_lane_whose_pull_request_someone_merged(self):
        self.plan("A")
        app, held = self.take("A", "s1")
        self.write(app, "A", {"facts/a.txt": "3\n"})
        self.lane("pr", "--title", "Facts", "--body-file", "-", session="s1", stdin=BODY)
        git("merge", "--quiet", "lane/A", cwd=self.root)
        text = self.lane("queue", session="s1")
        self.assertIn("Pull request #1 was merged already, so A is finished", text)

    def test_giving_up_on_a_session(self):
        self.write_plan('name = "three"\n[[lane]]\nid = "A"')
        self.brief("A")
        self.lane("start")
        self.take("A", "s1")
        self.assertIn("last sign of life", self.lane("takeover", "A", "it is gone", session="s2", code=REFUSED))
        self.assertIn("You hold A now", self.lane("takeover", "A", "my id changed", "--force", session="s2"))
        self.assertIn("lost A", self.lane("next", session="s1"))
        self.lane("abandon", "A", "gone too")
        self.assertIn("no longer holds A", self.lane("gate", session="s2", code=NOT_YOURS))

    def test_a_long_command(self):
        python = sys.executable
        self.assertIn("passed in", self.lane("run", "--no-lock", "--", python, "-c", "print(1)"))
        self.assertIn("failed with exit code 7", self.lane("run", "--", python, "-c", "raise SystemExit(7)", code=7))

    def test_the_commands_of_a_lane_run_in_its_worktree(self):
        """A session that is still in the main checkout would test the wrong files, and call that a pass."""
        self.plan("A")
        app, _ = self.take("A", "s1")
        here = [sys.executable, "-c", "import os; print(os.getcwd())"]
        for folder, expected in ((self.root / "facts", ""), (app.repo.worktree("A") / "facts", "facts")):
            with contextlib.chdir(folder):
                said = self.lane("run", "--", *here, session="s1")
            self.assertIn(f'"{app.repo.worktree("A") / expected}"', said)
        with contextlib.chdir(self.root / "facts"):
            self.assertIn(f'"{self.root / "facts"}"', self.lane("run", "--", *here, session="boss"))

    def test_a_long_command_ends_when_the_session_loses_its_lane(self):
        """What it tests then are the files of the next session, and its result would count as theirs."""
        path = self.root / "lanecrew.toml"
        path.write_text(path.read_text(encoding="utf-8") + '[project]\nsetup = "prepare"\n', encoding="utf-8")
        boss = self.plan("A")

        def run(cfg, command, folder, name, minutes, env, wanted):
            before = wanted()
            lanes.abandon(boss.store, "A", "no sign of life")
            self.assertEqual((before, wanted()), (True, False), command)
            return jobs.Result(0, 1, Path("x.log"), "")

        for number, words in enumerate((("setup",), ("gate",), ("run", "--", "make"))):
            app, _ = self.take("A", f"s{number}")
            if words == ("setup",):
                self.write(app, "A", {"facts/a.txt": "3\n"})
            with mock.patch.object(jobs, "run", run):
                self.assertIn("no longer holds A", self.lane(*words, session=f"s{number}", code=NOT_YOURS))
        self.assertEqual(boss.store.all("SELECT * FROM receipts"), [])

    def test_help_names_every_command(self):
        text = self.lane("-h")
        parser = cli.build_parser()
        names = next(iter(parser._subparsers._group_actions)).choices
        self.assertEqual([name for name in names if f"  {name} " not in text], [])
        for role in ("worker", "orchestrator"):
            self.assertIn(f"lane guide {role}", self.lane("prompt", role))


class SettingUp(ProjectTest):
    def fresh(self, **files):
        root = self.root.parent / "fresh"
        root.mkdir()
        for name, text in files.items():
            (root / name).write_text(text, encoding="utf-8")
        git("init", "--quiet", "--initial-branch", "trunk", cwd=root)
        return root

    def test_init_writes_what_is_missing_and_nothing_else(self):
        root = self.fresh(**{"Cargo.toml": ""})
        text = project.init(root)
        self.assertIn("cargo test", text)
        settings = (root / "lanecrew.toml").read_text(encoding="utf-8")
        self.assertIn('main = "trunk"', settings)
        self.assertIn('mode = "local"', settings)
        hook = root / ".git" / "hooks" / "pre-push"
        self.assertIn("lane hook pre-push", hook.read_text(encoding="utf-8"))
        (root / "lanecrew.toml").write_text(settings.replace("cargo test", "make"), encoding="utf-8")
        text = project.init(root)
        self.assertIn("exists already", text)
        self.assertIn("The pre-push hook is installed", text)
        self.assertIn("make", (root / "lanecrew.toml").read_text(encoding="utf-8"))
        self.assertNotIn("is pushed", text)
        self.assertEqual(config.load(root).ports.names, [])

    def test_the_rules_of_a_project_are_its_own(self):
        rules = self.root / "lanecrew-rules.md"
        self.assertIn("Wrote lanecrew-rules.md", project.init(self.root))
        self.assertIn("Mistakes to look for", rules.read_text(encoding="utf-8"))
        self.assertIn("lanecrew-rules.md says nothing about this project yet", project.doctor(self.root)[1])
        rules.write_text("- Amounts are whole cents.\n", encoding="utf-8")
        text = project.init(self.root)
        self.assertNotIn("lanecrew-rules.md", text)
        self.assertIn("/lanecrew:setup", text)
        self.assertEqual(rules.read_text(encoding="utf-8"), "- Amounts are whole cents.\n")
        self.assertIn("lanecrew-rules.md has the rules of this project", project.doctor(self.root)[1])

    def test_init_gives_the_lanes_of_a_web_app_port_numbers(self):
        root = self.fresh(**{"package.json": '{"scripts": {"dev": "vite", "test": "vitest"}}'})
        self.assertIn("a port number of its own, in PORT", project.init(root))
        self.assertEqual(config.load(root).ports.names, ["PORT"])
        with mock.patch.object(project.shutil, "which", return_value="lane"):
            self.assertIn("ok   Every lane has port numbers of its own, from 20000 on: PORT", project.doctor(root)[1])

    def test_init_says_that_work_is_pushed(self):
        root = self.fresh()
        git("remote", "add", "origin", "https://example.invalid/shop.git", cwd=root)
        text = project.init(root)
        self.assertIn('is pushed to trunk on origin. To try it without that: remote = "" and mode = "local"', text)

    def test_a_hook_of_your_own_is_not_touched(self):
        root = self.fresh()
        hook = root / ".git" / "hooks" / "pre-push"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nmake lint\n", encoding="utf-8")
        self.assertIn("Add this line to it", project.init(root))
        self.assertNotIn("lane", hook.read_text(encoding="utf-8"))

    def test_guessing_the_commands(self):
        folder = self.root.parent / "guess"
        folder.mkdir()
        self.assertEqual(project.guess_commands(folder), ("", ""))
        (folder / "Makefile").write_text("build:\n\ttrue\ntest: build\n\ttrue\n", encoding="utf-8")
        self.assertEqual(project.guess_commands(folder), ("", "make test"))
        (folder / "package.json").write_text('{"scripts": {"test": "vitest"}}', encoding="utf-8")
        self.assertEqual(project.guess_commands(folder), ("npm install", "npm test"))
        (folder / "pnpm-lock.yaml").touch()
        self.assertEqual(project.guess_commands(folder), ("pnpm install --frozen-lockfile", "pnpm test"))
        (folder / "package.json").write_text("{broken", encoding="utf-8")
        self.assertEqual(project.guess_commands(folder), ("", "make test"))  # a file that says how to test goes first

    def test_guessing_the_commands_of_other_languages(self):
        windows = os.name == "nt"
        for files, expected in (
            ({"pom.xml": ""}, ("", "mvn -B verify")),
            ({"pom.xml": "", "mvnw": ""}, ("", ".\\mvnw -B verify" if windows else "./mvnw -B verify")),
            ({"Shop.sln": ""}, ("", "dotnet test")),
            ({"Shop.slnx": ""}, ("", "dotnet test")),
            ({"composer.json": '{"scripts": {"test": "pest"}}'}, ("composer install", "composer test")),
            ({"composer.json": "{}", "phpunit.xml.dist": ""}, ("composer install", "composer exec phpunit")),
            ({"composer.json": "{}"}, ("composer install", "")),
            ({"package.json": '{"scripts": {"test": "x"}}', "bun.lock": ""}, ("bun install --frozen-lockfile", "bun run test")),
            # a PHP project that has some JavaScript, and says only for the PHP how it is tested
            ({"package.json": "{}", "composer.json": '{"scripts": {"test": "pest"}}'}, ("composer install", "composer test")),
            ({"package.json": "{}"}, ("npm install", "")),
        ):
            folder = Path(tempfile.mkdtemp(dir=self.root.parent))
            for name, text in files.items():
                (folder / name).write_text(text, encoding="utf-8")
            self.assertEqual(project.guess_commands(folder), expected, files)

    def test_the_doctor(self):
        with mock.patch.object(project.shutil, "which", return_value="lane"):
            code, text = project.doctor(self.root)
        self.assertEqual(code, 0, text)
        self.assertIn("ok   The gate command is", text)
        self.assertIn("note The conductor is not running", text)
        path = self.root / "lanecrew.toml"
        path.write_text('[project]\nmain = "nowhere"\n[queue]\nmode = "local"\n', encoding="utf-8")
        with mock.patch.object(project.shutil, "which", return_value=None):
            code, text = project.doctor(self.root)
        self.assertEqual(code, 1)
        for words in ("FIX  There is no branch nowhere", "FIX  No gate command is set", "FIX  `lane` is not on the PATH"):
            self.assertIn(words, text)

    def test_commits_that_only_this_computer_has(self):
        remote = self.root.parent / "remote.git"
        git("clone", "--quiet", "--bare", str(self.root), str(remote), cwd=self.root)
        git("remote", "add", "origin", str(remote), cwd=self.root)
        git("fetch", "--quiet", "origin", cwd=self.root)
        app, words = self.plan("A", start=False), "main is 1 commit ahead of origin, and lanes start from what origin has"
        self.assertNotIn("ahead", project.doctor(self.root)[1] + orchestrator.check(app)[1])
        git("commit", "--quiet", "--allow-empty", "-m", "the settings", cwd=self.root)
        for text in (project.doctor(self.root)[1], orchestrator.check(app)[1], orchestrator.start(app)):
            self.assertIn(words, text)

    def test_the_doctor_on_github(self):
        app = self.app()
        app.repo.remote = "origin"
        app.forge = mock.Mock(slug="o/old")
        app.cfg.queue.mode = "github"
        answers = {"": {"full_name": "O/new", "permissions": {"push": True}}, "branches/main": {"protected": True}}
        app.forge.api = answers.__getitem__
        with mock.patch.object(project.shutil, "which", return_value="gh"):
            text = "\n".join(f"{level} {text}" for level, text in project.check_github(app))
        for words in (
            "fix o/old is called O/new now. Give Git its new address: git remote set-url origin",
            "ok `gh` can write to O/new",
            "neither signed commits nor a linear history may be required",
            'With [queue] mode = "manual" people merge',
            "fix No workflow runs on queue branches",
        ):
            self.assertIn(words, text)
        app.cfg.queue.checks = ["jenkins"]
        with mock.patch.object(project.shutil, "which", return_value="gh"):
            text = "\n".join(f"{level} {text}" for level, text in project.check_github(app))
        self.assertIn("note No GitHub workflow runs on queue branches, so another CI system has to report there: jenkins", text)

    def test_the_doctor_counts_the_workflows(self):
        """With one, nothing lands when it does not start. With two, the queue would have to know that one is missing."""
        app = self.app()
        app.repo.remote, app.cfg.queue.mode, app.forge = "origin", "github", mock.Mock(slug="o/r")
        app.forge.api = {"": {"full_name": "o/r", "permissions": {"push": True}}, "branches/main": {}}.__getitem__
        folder = self.root / ".github" / "workflows"
        folder.mkdir(parents=True)

        def doctor():
            with mock.patch.object(project.shutil, "which", return_value="gh"):
                return "\n".join(f"{level} {text}" for level, text in project.check_github(app))

        (folder / "unit.yml").write_text('on: {push: {branches: ["queue/**"]}}', encoding="utf-8")
        self.assertIn("ok A workflow runs on queue branches", doctor())
        self.assertNotIn("note", doctor())
        (folder / "browser.yml").write_text('on: {push: {branches: ["queue/**"]}}', encoding="utf-8")
        self.assertIn("note 2 workflows run on queue branches, and [queue] checks is empty", doctor())
        app.cfg.queue.checks = ["unit", "browser"]
        self.assertNotIn("note", doctor())


if __name__ == "__main__":
    unittest.main()
