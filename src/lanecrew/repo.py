"""Git, run as a subprocess.

Everything happens in the lanes' worktrees or in the object database. The only call that touches your own checkout is
`land` in a repository without a remote, and it only fast-forwards.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from functools import cached_property
from pathlib import Path

from .config import Config
from .errors import FAILED, LaneError

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # Windows: no console window when there is no console
INHERITED = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX")  # set inside Git hooks; they redirect every call
NETWORK_SECONDS = 240  # a server that never answers must not stop the conductor for good


class Repo:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.root = cfg.root

    # ---- running git

    def attempt(
        self, *args: str, cwd: Path | None = None, env: dict | None = None, seconds: float | None = None
    ) -> subprocess.CompletedProcess:
        """Run git and return the result, whatever it is. With `seconds`, a call that takes longer is ended and has failed."""
        full = {key: value for key, value in os.environ.items() if key not in INHERITED}
        full.update({"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}, **(env or {}))
        with subprocess.Popen(
            ["git", *args],
            cwd=cwd or self.root,
            env=full,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=NO_WINDOW,
        ) as process:
            try:
                out, err = process.communicate(timeout=seconds)
            except subprocess.TimeoutExpired:
                _end(process)
                return subprocess.CompletedProcess(process.args, 1, "", f"no answer within {seconds:.0f} seconds")
            except BaseException:
                _end(process)
                raise
        return subprocess.CompletedProcess(process.args, process.returncode, out, err)

    def git(self, *args: str, cwd: Path | None = None, env: dict | None = None) -> str:
        """Run git and return what it printed. A failure raises with Git's own words."""
        done = self.attempt(*args, cwd=cwd, env=env)
        if done.returncode:
            raise LaneError(f"git {args[0]} failed: {_words(done)}", FAILED)
        return done.stdout

    # ---- reading

    @cached_property
    def remote(self) -> str:
        """The configured remote, or "" when the repository has none by that name."""
        name = self.cfg.project.remote
        return name if name in self.git("remote").split() else ""

    @property
    def main_ref(self) -> str:
        main = self.cfg.project.main
        return f"refs/remotes/{self.remote}/{main}" if self.remote else f"refs/heads/{main}"

    @property
    def main_name(self) -> str:
        """The main branch as a person writes it, for example "origin/main"."""
        return self.main_ref.removeprefix("refs/remotes/").removeprefix("refs/heads/")

    def landing_place(self) -> str:
        """What happens to work that has passed its tests, for people. In manual mode they do it themselves."""
        main = self.cfg.project.main
        if self.cfg.queue.mode == "manual":
            return f"people merge it into {main}"
        return f"it is pushed to {main} on {self.remote}" if self.remote else f"{main} moves here, and nothing is pushed"

    @cached_property
    def remote_url(self) -> str:
        return self.git("remote", "get-url", self.remote).strip() if self.remote else ""

    def rev(self, ref: str, cwd: Path | None = None) -> str:
        """The commit a name stands for, or ""."""
        return self.attempt("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", cwd=cwd).stdout.strip()

    def branch_in(self, folder: Path) -> str:
        """The branch that is checked out in a worktree, or ""."""
        return self.attempt("symbolic-ref", "--quiet", "HEAD", cwd=folder).stdout.strip().removeprefix("refs/heads/")

    def tree(self, ref: str) -> str:
        return self.git("rev-parse", "--verify", f"{ref}^{{tree}}").strip()

    def is_ancestor(self, older: str, newer: str) -> bool:
        return self.attempt("merge-base", "--is-ancestor", older, newer).returncode == 0

    def related(self, one: str, other: str) -> bool:
        """Whether two commits have a commit in common. Git refuses to merge two that have not."""
        return self.attempt("merge-base", one, other).returncode == 0

    def brings_back(self, commit: str, gone: str) -> str:
        """A commit that `commit` has from `gone`, which was the main branch once, and that the main branch has no more. Or ""."""
        shared = self.attempt("merge-base", "--all", gone, commit).stdout.split()
        return next((one for one in shared if not self.is_ancestor(one, self.main_ref)), "")

    def base(self, commit: str) -> str:
        """The commit of the main branch that a lane's work stands on, or "" when it has nothing in common with main."""
        return self.attempt("merge-base", self.main_ref, commit).stdout.strip()

    def apart(self) -> tuple[int, int]:
        """How many commits of the main branch are only on this computer, and how many only on the remote."""
        here = self.rev(f"refs/heads/{self.cfg.project.main}")
        there = self.rev(self.main_ref) if self.remote else ""
        if not here or not there:
            return 0, 0
        ahead, behind = self.git("rev-list", "--left-right", "--count", f"{here}...{there}").split()
        return int(ahead), int(behind)

    def arrival(self, commit: str) -> str:
        """The commit that brought another one onto the main branch: a merge, or the commit itself after a fast-forward."""
        later = self.git("rev-list", "--reverse", "--ancestry-path", "--first-parent", f"{commit}..{self.main_ref}").split()
        return later[0] if later and self.rev(f"{later[0]}^") != commit else commit

    def dirty(self, cwd: Path) -> list[str]:
        """Changed and untracked files, as `git status` shows them. Ignored files don't count."""
        return self.git("status", "--porcelain", "--untracked-files=normal", cwd=cwd).splitlines()

    def changed(self, base: str, head: str) -> dict[str, str]:
        """{path: status letter} for what `head` changed since it left `base`."""
        words = self.git("diff", "--no-renames", "--name-status", "-z", f"{base}...{head}").split("\0")
        return dict(zip(words[1::2], words[0::2], strict=False))

    def diff(self, base: str, head: str) -> str:
        """What `head` changed since it left `base`, in the one form that integrity.py reads, whatever Git's settings say."""
        plain = ("--no-renames", "--no-color", "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/")
        return self.git("-c", "core.quotePath=false", "diff", *plain, "--unified=0", f"{base}...{head}")

    def blobs(self, commit: str, paths: list[str]) -> dict[str, str]:
        """{path: what identifies its contents} for those of the files that a commit has."""
        lines = self.git("ls-tree", "-r", "-z", commit, "--", *paths).split("\0") if paths else []
        return {path: contents for contents, _, path in (line.partition("\t") for line in lines) if path}

    # ---- fetching, pushing, landing

    def fetch(self) -> None:
        """Bring the remote's main branch up to date. Without a remote there is nothing to do."""
        if not self.remote:
            return
        main = self.cfg.project.main
        spec = f"+refs/heads/{main}:refs/remotes/{self.remote}/{main}"
        for wait in (1, 2, 0):
            done = self.attempt("fetch", "--quiet", self.remote, spec, seconds=NETWORK_SECONDS)
            if done.returncode == 0:
                return
            if "lock" not in done.stderr:  # another fetch holds the ref only for a moment; anything else is a real failure
                break
            time.sleep(wait)
        raise LaneError(f"git fetch {self.remote} {main} failed: {_words(done)}", FAILED)

    def fetch_change(self, number: int, commit: str) -> None:
        """Get a commit of a pull request on GitHub that was pushed from another computer, or comes from a fork."""
        if self.rev(commit):
            return
        done = self.attempt("fetch", "--quiet", self.remote, f"refs/pull/{number}/head", seconds=NETWORK_SECONDS)
        if done.returncode or not self.rev(commit):
            raise LaneError(f"Commit {commit[:10]} of pull request #{number} cannot be fetched: {_words(done)}", FAILED)

    def push_branch(self, branch: str) -> None:
        """Push a lane's own branch. A rebased one replaces the old version, but never a commit that someone else added."""
        if not self.remote:
            return
        safely = ("--force-with-lease", "--force-if-includes")  # the second one also holds after a `git fetch`
        done = self.attempt("push", "--quiet", *safely, "--set-upstream", self.remote, f"{branch}:{branch}")
        if "[rejected]" in done.stderr:
            raise LaneError(
                f"{branch} on {self.remote} has commits that yours does not have: someone added them. Run `git fetch` and "
                f"`git merge {self.remote}/{branch}`, then the gate, then this again."
            )
        if done.returncode:
            raise LaneError(f"git push of {branch} failed: {_words(done)}", FAILED)

    def land(self, commit: str, base: str) -> str:
        """Fast-forward the main branch from `base` to `commit`. Returns why it did not, or "".

        Main must still be exactly at `base`. Otherwise a commit that someone has just taken off it would come back.
        """
        main = self.cfg.project.main
        if self.remote:
            done = self._push(f"--force-with-lease=refs/heads/{main}:{base}", f"{commit}:refs/heads/{main}")
        elif self.rev(f"refs/heads/{main}") != base:
            return f"{main} is not at {base[:10]} any more"
        elif folder := self._checked_out_at(main):  # a person's own folder, with settings of their own, and files that Git ignores
            done = self.attempt("merge", "--quiet", "--ff-only", "--no-squash", "--no-overwrite-ignore", commit, cwd=folder)
            if not done.returncode and self.rev(f"refs/heads/{main}") != commit:
                return f"{main} has not moved. Is another branch checked out in {folder.as_posix()}?"
        else:
            done = self.attempt("update-ref", f"refs/heads/{main}", commit, base)
        return _words(done) if done.returncode else ""

    def publish(self, commit: str, branch: str) -> None:
        """Push the commit under test to a queue branch, where CI finds it. An older one on that branch is of no use any more."""
        done = self._push(f"+{commit}:refs/heads/{branch}")
        if done.returncode:
            raise LaneError(f"git push of {branch} failed: {_words(done)}", FAILED)

    def unpublish(self, branch: str) -> bool:
        """Remove a branch from the remote. With its full name, Git does not mind when it is not there."""
        return self._push("--delete", f"refs/heads/{branch}").returncode == 0

    def _push(self, *words: str) -> subprocess.CompletedProcess:
        """A push by the queue. The variable tells your own pre-push hook that this commit was tested already."""
        return self.attempt("push", "--quiet", self.remote, *words, env={"LANECREW_LANDING": "1"}, seconds=NETWORK_SECONDS)

    def _checked_out_at(self, branch: str) -> Path | None:
        folder = None
        for line in self.git("worktree", "list", "--porcelain").splitlines():
            if line.startswith("worktree "):
                folder = Path(line.split(" ", 1)[1])
            elif line == f"branch refs/heads/{branch}":
                return folder
        return None

    # ---- building the commit the queue tests

    def merge_tree(self, ours: str, theirs: str) -> tuple[str, list[str]]:
        """Merge two commits without a worktree: (tree, []) when it is clean, ("", conflicting files) when not."""
        clean, tree, files = self._merge(ours, theirs)
        return (tree, []) if clean else ("", files)

    def merged(self, ours: str, theirs: str) -> str:
        """The tree of such a merge, clean or not. A file that conflicts has Git's conflict marks in it."""
        return self._merge(ours, theirs)[1]

    def _merge(self, ours: str, theirs: str) -> tuple[bool, str, list[str]]:
        done = self.attempt("merge-tree", "--write-tree", "--name-only", "--no-messages", ours, theirs)
        if done.returncode not in (0, 1):
            raise LaneError(f"git merge-tree failed: {_words(done)} (it needs Git 2.38 or newer)", FAILED)
        tree, *files = [line for line in done.stdout.splitlines() if line.strip()]
        return done.returncode == 0, tree, files

    def commit_tree(self, tree: str, parents: list[str], message: str) -> str:
        flags = [word for parent in parents for word in ("-p", parent)]
        return self.git("commit-tree", tree, *flags, "-m", message).strip()

    # ---- worktrees

    def worktree(self, lane: str) -> Path:
        return self.cfg.worktrees / lane

    def add_worktree(self, lane: str) -> bool:
        """Give the lane its worktree and branch. Returns False when it already had them."""
        path, branch = self.worktree(lane), self.cfg.branch(lane)
        if (path / ".git").exists():
            return False
        self.git("worktree", "prune")
        path.parent.mkdir(parents=True, exist_ok=True)
        if self.rev(f"refs/heads/{branch}"):
            self.git("worktree", "add", "--quiet", str(path), branch)
        elif self._fetch_branch(branch):
            self.git("worktree", "add", "--quiet", "--track", "-b", branch, str(path), f"{self.remote}/{branch}")
        else:
            self.fetch()  # this one fails when the network does, so a lane never begins again by mistake
            self.git("worktree", "add", "--quiet", "--no-track", "-b", branch, str(path), self.main_ref)
        return True

    def _fetch_branch(self, branch: str) -> bool:
        """Whether the remote has this branch, for example from another computer. If so, it is here afterwards."""
        spec = f"+refs/heads/{branch}:refs/remotes/{self.remote}/{branch}"
        return bool(self.remote) and self.attempt("fetch", "--quiet", self.remote, spec, seconds=NETWORK_SECONDS).returncode == 0

    def remove_worktree(self, lane: str, landed: bool = False) -> str:
        """Remove a lane's worktree and branch, unless that would lose work. Returns why they were kept, or "".

        `landed` says that the caller knows the worktree's commit has landed. Git cannot tell when a person squashed it.
        """
        path, branch = self.worktree(lane), self.cfg.branch(lane)
        here, last = self.rev("HEAD", cwd=path) if path.exists() else "", self.rev(f"refs/heads/{branch}")
        if path.exists() and self.dirty(path):
            return "it has uncommitted files"
        for commit in filter(None, (here, last)):  # not the same when something else is checked out there
            if not (landed and commit == here) and not self.is_ancestor(commit, self.main_ref):
                return "it has commits that are not on the main branch"
        if path.exists():
            done = self.attempt("worktree", "remove", str(path))
            if done.returncode:
                return _words(done)
        if last:
            self.attempt("branch", "--quiet", "-D", branch)
            if self.remote:  # the lease keeps the remote's branch when it has a commit that this one does not have
                lease = f"--force-with-lease=refs/heads/{branch}:{last}"
                self.attempt("push", "--quiet", lease, self.remote, f":refs/heads/{branch}", seconds=NETWORK_SECONDS)
        return ""


def github_slug(url: str) -> tuple[str, str]:
    """(host, "owner/name") from a remote URL, or ("", "")."""
    match = re.search(r"(?:@|://(?:[^/@]*@)?)([^/:@]+)(?::\d+)?[:/]+([^/:]+/[^/]+?)(?:\.git)?/?$", url)
    return (match.group(1).lower(), match.group(2)) if match else ("", "")


def _end(process: subprocess.Popen) -> None:
    """Stop git. On Windows the helper that it started has to go too: it would keep the pipes open."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True, creationflags=NO_WINDOW)
    process.kill()


def _words(done: subprocess.CompletedProcess) -> str:
    text = " ".join((done.stderr or done.stdout).split())
    return text[:400] or f"exit code {done.returncode}"
