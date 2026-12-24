"""Where `lane` starts. Hooks run after every tool call, so they get a way in that loads only what they need."""

import signal
import sys


def entry() -> None:
    for stream in (sys.stdout, sys.stderr):
        # Titles and logs may hold anything. And each line is written at once, also to a file or a pipe that someone follows.
        stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    # A background wait that is stopped should clean up after itself, which a plain SIGTERM would not let it do.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    if sys.argv[1:2] == ["hook"]:
        from .hooks import main

        sys.exit(main(sys.argv[2:]))
    from .cli import main as lane

    sys.exit(lane())


if __name__ == "__main__":
    entry()
