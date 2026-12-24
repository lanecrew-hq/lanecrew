"""A command ends together with the `lane` process that runs it, also when that process is killed.

Claude Code stops background commands, and being killed leaves no time to clean up. What the command has started would go on: a
test suite that nobody waits for, or an app that still holds its port when the next one starts.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
from contextlib import contextmanager


@contextmanager
def leash(process: subprocess.Popen):
    """End the command if this process dies before the block has ended. What it leaves running after that may stay.

    Gives a function that ends it now with everything it has started. On Windows nothing else finds a program whose parent has
    ended already; elsewhere the process group does.
    """
    end_all, let_go = _job_object(process) if os.name == "nt" else (lambda: None, _guard(process))
    try:
        yield end_all
    finally:
        let_go()


def _job_object(process: subprocess.Popen):
    """Windows can end everything in a job object when nobody has it open any more, and only this process has it open."""
    kernel = ctypes.WinDLL("kernel32")
    kernel.CreateJobObjectW.restype = ctypes.c_void_p
    job = ctypes.c_void_p(kernel.CreateJobObjectW(None, None))

    def ends_with_us(yes: bool) -> None:
        limits = (ctypes.c_uint64 * 18)()  # an empty JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        limits[2] = 0x2000 if yes else 0  # its LimitFlags: JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        kernel.SetInformationJobObject(job, 9, limits, ctypes.sizeof(limits))  # 9 is JobObjectExtendedLimitInformation

    def end_all() -> None:
        kernel.TerminateJobObject(job, 1)

    def let_go() -> None:
        ends_with_us(False)
        kernel.CloseHandle(job)

    ends_with_us(True)
    kernel.AssignProcessToJobObject(job, ctypes.c_void_p(int(process._handle)))
    return end_all, let_go


def _guard(process: subprocess.Popen):
    """Elsewhere a small process listens to this one. When the line goes dead without a word, it ends the command.

    It looks every second whether that has worked: the number of a command that is gone may be given to another one.
    """
    wait = 'for _ in 1 2 3 4 5; do sleep 1; kill -0 "-$0" || exit 0; done'
    script = f'read -r word || {{ kill -TERM "-$0" && {wait} && kill -KILL "-$0"; }}'
    quiet = subprocess.DEVNULL
    words = ["sh", "-c", script, str(process.pid)]
    guard = subprocess.Popen(words, stdin=subprocess.PIPE, stdout=quiet, stderr=quiet, start_new_session=True)
    return lambda: guard.communicate(b"\n")
