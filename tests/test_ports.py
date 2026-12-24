"""Port numbers for every lane, the commands that get them, and `lane serve`, which runs the app of a lane."""

import contextlib
import os
import socket
import subprocess
import sys
import time
import unittest
import urllib.request
from unittest import mock

from lanecrew import jobs, lanes, orchestrator, ports, qa, worker
from lanecrew.errors import LaneError

from support import CommandTest, ProjectTest, git

NAMES = '[ports]\nnames = ["PORT", "API_PORT"]\n'
SHOW = "import os\nprint(*(f'{name}={os.environ.get(name)}' for name in ('LANECREW_LANE', 'PORT', 'API_PORT')))\n"
SERVER = """\
import http.server, os, socketserver, threading

threading.Timer(600, os._exit, [1]).start()  # in case a test does not stop it

class Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(open("facts/page.txt", "rb").read())

    def log_message(self, *words):
        pass

class Server(socketserver.TCPServer):  # an HTTPServer first asks for the computer's name, which takes half a minute on some Macs
    allow_reuse_address = True

Server(("127.0.0.1", int(os.environ["PORT"])), Page).serve_forever()
"""


class Numbers(ProjectTest):
    """Who gets which. What other programs use is only played."""

    settings = NAMES

    def setUp(self):
        super().setUp()
        self.busy = set()
        patch = mock.patch.object(ports, "taken", side_effect=lambda port: port in self.busy)
        patch.start()
        self.addCleanup(patch.stop)

    def first(self, app, *owners):
        return [int(ports.of(app.cfg, app.store, owner)["PORT"]) for owner in owners]

    def test_each_lane_has_ten_of_its_own_and_keeps_them(self):
        app = self.plan("A", "B", "C")
        self.assertEqual(ports.of(app.cfg, app.store, "A"), {"PORT": "20000", "API_PORT": "20001"})
        self.assertEqual(self.first(app, "B", ports.QUEUE, "C"), [20010, 20020, 20030])
        self.busy = set(range(20000, 20040))  # their own apps are running
        self.assertEqual(self.first(app, "C", "A", ports.QUEUE), [20030, 20000, 20020])

    def test_ten_that_another_program_uses_one_of_are_left_out(self):
        self.busy = {20003, 20019}
        self.assertEqual(self.first(self.plan("A", "B"), "A", "B"), [20020, 20030])

    def test_a_lane_that_has_landed_gives_them_back(self):
        app = self.plan("A", "B", "C")
        self.first(app, ports.QUEUE, "A", "B")
        app.store.run("UPDATE lanes SET state = ? WHERE id = 'A'", lanes.DONE)
        self.assertEqual(self.first(app, "C", "B", ports.QUEUE), [20010, 20020, 20000])

    def test_settings_that_change_during_a_batch(self):
        app = self.plan("A", "B")
        self.first(app, "A")
        app.cfg.ports.names = ["WEB"]
        self.assertEqual(ports.of(app.cfg, app.store, "A"), {"WEB": "20000"})
        app.cfg.ports.first = 30000
        self.assertEqual([ports.of(app.cfg, app.store, lane)["WEB"] for lane in "AB"], ["30000", "30010"])

    def test_copies_that_are_soon_gone_get_others_for_that_time(self):
        app = self.plan("A", "B")
        self.first(app, "A")
        self.busy = {20015}
        spare = ports.spare(app.cfg, app.store, 2)
        self.assertEqual(spare, [{"PORT": "20020", "API_PORT": "20021"}, {"PORT": "20030", "API_PORT": "20031"}])
        self.assertEqual(self.first(app, "B"), [20020])

    def test_when_none_are_free(self):
        app = self.plan("A")
        app.cfg.ports.first = 65000
        self.busy = set(range(65000, 65536, 5))
        with self.assertRaisesRegex(LaneError, "from 65000 on.*first"):
            ports.of(app.cfg, app.store, "A")

    def test_without_names_there_are_none(self):
        app = self.plan("A")
        app.cfg.ports.names = []
        self.assertEqual((ports.of(app.cfg, app.store, "A"), ports.text(app.cfg, app.store, "A")), ({}, ""))
        self.assertIsNone(app.store.get("ports"))

    def test_sessions_testers_and_people_are_told(self):
        self.plan({"id": "A", "qa": True}, "B")
        app, held = self.take("A", "s1")
        self.busy = {20001}
        told = "PORT=20010, API_PORT=20011"  # because 20001 is in use
        texts = [worker.briefing(app, held, True), worker.next_step(app), orchestrator.show(app, "A"), qa.ask(app, held, "design")]
        for text in texts:
            self.assertIn(told, text)
        self.busy = {20010}
        self.assertIn("PORT=20010 (in use now), API_PORT=20011", orchestrator.show(app, "A"))
        self.assertNotIn("PORT=", orchestrator.show(app, "B"))  # nobody works on it


class Taken(unittest.TestCase):
    """Whether a port is in use, asked of real sockets."""

    def listen(self, family, host, reuse=True, both=False):
        server = socket.socket(family, socket.SOCK_STREAM)
        self.addCleanup(server.close)
        if reuse:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if family == socket.AF_INET6:
            server.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0 if both else 1)
        server.bind((host, 0))
        server.listen()
        return server, server.getsockname()[1]

    def test_every_kind_of_server_is_noticed(self):
        kinds = [(socket.AF_INET, "127.0.0.1", False), (socket.AF_INET, "0.0.0.0", False)]
        if socket.has_ipv6:
            kinds += [(socket.AF_INET6, "::1", False), (socket.AF_INET6, "::", False), (socket.AF_INET6, "::", True)]
        for family, host, both in kinds:
            for reuse in (False, True):
                try:
                    server, port = self.listen(family, host, reuse, both)
                except OSError:  # this computer has no IPv6
                    continue
                self.assertTrue(ports.taken(port), (host, both, reuse))
                server.close()
                self.assertFalse(ports.taken(port), (host, both, reuse))

    def test_one_that_has_just_ended_is_not_in_the_way(self):
        """The system remembers a connection for a minute after the server has closed it. A new server gets the port all the same."""
        server, port = self.listen(socket.AF_INET, "127.0.0.1")
        with socket.create_connection(("127.0.0.1", port)) as client:
            server.accept()[0].close()
            self.assertEqual(client.recv(1), b"")
        server.close()
        self.assertFalse(ports.taken(port))


class Commands(CommandTest):
    """Every command that runs for a lane has its numbers, and the queue's own test has others."""

    settings = NAMES

    def setUp(self):
        super().setUp()
        (self.root / "show.py").write_text(SHOW, encoding="utf-8")
        git("add", "show.py", cwd=self.root)
        git("commit", "--quiet", "-m", "show", cwd=self.root)
        text = (self.root / "lanecrew.toml").read_text(encoding="utf-8").replace("check.py", "show.py")
        setup = f"""[project]\nsetup = '"{sys.executable}" show.py'\n"""
        (self.root / "lanecrew.toml").write_text(text + setup, encoding="utf-8")
        patch = mock.patch.object(ports, "taken", return_value=False)
        patch.start()
        self.addCleanup(patch.stop)

    def test_they_all_get_the_same(self):
        self.plan("A", "B")
        app, held = self.take("A", "s1")
        self.take("B", "s2")
        command = [sys.executable, "show.py"]
        said = {
            "setup": worker.set_up(app, held)[1],
            "gate": jobs.gate(app.cfg, app.store, app.repo, held, "s1").tail,
            "run": self.lane("run", "--", *command, session="s1"),  # it goes to the worktree by itself
            "tester": qa._run(app, held, f'"{sys.executable}" show.py').tail,
        }
        for name, text in said.items():
            self.assertIn("LANECREW_LANE=A PORT=20000 API_PORT=20001", text, name)
        self.assertIn("PORT=20010", self.lane("run", "--", *command, session="s2"))
        with contextlib.chdir(self.root):
            self.assertIn("LANECREW_LANE=None PORT=None", self.lane("run", "--", *command, session="boss"))  # it holds no lane

    def test_the_queue_has_its_own(self):
        app = self.plan("A")
        self.take("A", "s1")
        ports.of(app.cfg, app.store, "A")
        commit = git("rev-parse", "main", cwd=self.root).strip()
        app.store.set("queue_check", {"commit": commit, "at": self.clock()})
        self.assertIn("LANECREW_LANE=None PORT=20010 API_PORT=20011", jobs.queue_check(app.cfg, app.store, app.repo, commit).tail)
        (log,) = app.cfg.path("logs").glob("queue-setup-*")
        self.assertIn("PORT=20010", log.read_text(encoding="utf-8"))


class Serving(CommandTest):
    """`lane serve` with real servers, in processes of their own."""

    # Real numbers, and other ones than another run of these tests at the same time
    settings = f"{NAMES}first = {21000 + os.getpid() % 1000 * 10}\n"

    def serve(self, session, *words):
        """Start `lane serve` in the main checkout, which is the wrong folder. Returns the process and its output file."""
        out = self.root.parent / f"{session or 'person'}.txt"
        env = {**os.environ, "LANECREW_SESSION": session, "CLAUDE_CODE_SESSION_ID": "", "PYTHONUNBUFFERED": "1"}
        command = [sys.executable, "-P", "-m", "lanecrew", "serve", *words, "--", sys.executable, "server.py"]
        with open(out, "wb") as file:
            process = subprocess.Popen(
                command, cwd=self.root, env=env, stdin=subprocess.DEVNULL, stdout=file, stderr=file, start_new_session=True
            )
        self.addCleanup(lambda: process.poll() is None and jobs.stop_tree(process))
        return process, out

    def page(self, app, lane, process, out):
        """What a browser would see."""
        address = f"http://127.0.0.1:{ports.of(app.cfg, app.store, lane)['PORT']}/"
        for _ in range(600):
            try:
                with urllib.request.urlopen(address, timeout=5) as answer:
                    return answer.read().decode()
            except OSError:
                self.assertIsNone(process.poll(), out.read_text(encoding="utf-8"))
                time.sleep(0.1)
        self.fail(f"nothing answers at {address}")

    def test_two_lanes_show_their_own_app_at_the_same_time(self):
        self.plan("A", "B")
        started = {}
        for lane in "AB":
            app, held = self.take(lane, f"s-{lane}")
            self.write(app, lane, {"server.py": SERVER, "facts/page.txt": f"page of {lane}"})
            started[lane] = app, held, *self.serve(f"s-{lane}")
        for lane, (app, _, process, out) in started.items():
            self.assertEqual(self.page(app, lane, process, out), f"page of {lane}")
            self.assertFalse(jobs.running(app.store, f"s-{lane}"))  # an app that runs says nothing about its session
        app, held, process, out = started["A"]
        text = out.read_text(encoding="utf-8")
        for words in (f"PORT={ports.of(app.cfg, app.store, 'A')['PORT']}", "/logs/A-app-", "ends by itself when this session lets go of A"):
            self.assertIn(words, text)

        lanes.end(app.store, held, lanes.QUEUED, "pull request #1")
        self.assertEqual(process.wait(60), 0)
        self.assertIn("This session has let go of A, so", out.read_text(encoding="utf-8"))
        self.assertFalse(ports.taken(int(ports.of(app.cfg, app.store, "A")["PORT"])))
        app, held, process, out = started["B"]
        self.assertEqual(self.page(app, "B", process, out), "page of B")  # the other one is left alone
        lanes.end(app.store, held, lanes.QUEUED, "pull request #2")
        self.assertEqual(process.wait(60), 0)

    def test_a_person_can_look_at_the_app_of_a_lane(self):
        self.plan("A")
        app, held = self.take("A", "s1")
        self.write(app, "A", {"server.py": SERVER, "facts/page.txt": "page of A"})
        process, out = self.serve("", "--lane", "A")
        self.assertEqual(self.page(app, "A", process, out), "page of A")
        lanes.end(app.store, held, lanes.PAUSED, "waits")
        self.assertEqual(process.wait(60), 0)

    def test_the_app_does_not_outlive_a_command_that_was_killed(self):
        """Claude Code stops background commands, and being killed leaves no time to clean up."""
        self.plan("A")
        app, _ = self.take("A", "s1")
        self.write(app, "A", {"server.py": SERVER, "facts/page.txt": "page of A"})
        process, out = self.serve("s1")
        self.assertEqual(self.page(app, "A", process, out), "page of A")
        process.kill()
        process.wait()
        port = int(ports.of(app.cfg, app.store, "A")["PORT"])
        for _ in range(300):
            if not ports.taken(port):
                break
            time.sleep(0.1)
        self.assertFalse(ports.taken(port))

    def test_an_app_that_ends_says_why(self):
        self.plan("A")
        app, _ = self.take("A", "s1")
        (app.repo.worktree("A") / "sub").mkdir()
        code = "import os, sys; sys.exit(os.path.basename(os.getcwd()) + ': no database')"
        before = os.getcwd()
        self.addCleanup(os.chdir, before)
        os.chdir(app.repo.worktree("A") / "sub")  # a part of the project may have an app of its own
        text = self.lane("serve", "--", sys.executable, "-c", code, session="s1", code=1)
        self.assertIn("failed with exit code 1", text)
        self.assertIn("sub: no database", text)


if __name__ == "__main__":
    unittest.main()
