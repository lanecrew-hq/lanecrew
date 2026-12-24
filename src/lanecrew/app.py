"""What every command needs: the settings, the state, the repository, and who is asking."""

from __future__ import annotations

import os
import time
from functools import cached_property
from pathlib import Path

from . import config, scheduler
from . import plan as plans
from .config import Config
from .plan import Plan
from .repo import Repo
from .scheduler import Decisions
from .store import Store


def current_session() -> str:
    """The Claude Code session that runs this command, or "" for a person in a plain terminal."""
    return os.environ.get("LANECREW_SESSION") or os.environ.get("CLAUDE_CODE_SESSION_ID", "")


class App:
    def __init__(self, root: Path | None = None, session: str | None = None, clock=time.time, cfg: Config | None = None):
        self.cfg = cfg or config.load(root)
        ignore = self.cfg.path(".gitignore")
        if not ignore.exists():  # the state folder ignores itself, so nobody commits a batch's state by accident
            ignore.parent.mkdir(parents=True, exist_ok=True)
            ignore.write_text("*\n", encoding="utf-8")
        self.store = Store(self.cfg.path("state.db"), clock)
        self.repo = Repo(self.cfg)
        self.session = current_session() if session is None else session

    def close(self) -> None:
        self.store.close()

    @cached_property
    def forge(self):
        from . import forge  # not needed by the hooks that run after every tool call

        return forge.connect(self.cfg, self.repo, self.store)

    def plan(self) -> Plan:
        return plans.load(self.cfg)

    def advance(self) -> Decisions:
        return scheduler.advance(self.cfg, self.store)

    def notes_path(self, lane: str) -> Path:
        """Where a lane's sessions leave each other what the next one has to know."""
        return self.cfg.path("notes", f"{lane}.md")

    def conductor_runs(self) -> bool:
        limit = max(300, 3 * self.cfg.conductor.interval_seconds)
        last = self.store.get("conductor", {})
        # no process: a scheduler starts `lane conductor --once` again and again
        return self.store.now() - last.get("beat", 0) < limit and (not last.get("pid") or process_runs(last["pid"]))


def process_runs(pid: int) -> bool:
    """Whether a process is alive. When its number was given to another one, this says yes."""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass  # it belongs to someone else, so it is there
        return True
    import ctypes

    kernel, code = ctypes.windll.kernel32, ctypes.c_ulong()
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    kernel.GetExitCodeProcess(handle, ctypes.byref(code))
    kernel.CloseHandle(handle)
    return code.value == 259  # STILL_ACTIVE
