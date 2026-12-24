"""Run the tests, every test class in a process of its own and several at a time.

Everything: python tests/run.py. Some modules or classes: python tests/run.py test_queue test_github.Landing
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent / "src"
LIMIT = float(os.environ.get("LANECREW_TEST_LIMIT", 400))  # seconds for one class; a busy computer may need more
OWN = ("LANECREW_SESSION", "LANECREW_ROOT", "LANECREW_LANDING", "CLAUDE_CODE_SESSION_ID")  # the tests play their own sessions


def classes(names: list[str]) -> list[str]:
    """Every test class in these modules, the ones with the most tests first."""
    found: Counter = Counter()

    def collect(suite) -> None:
        for test in suite:
            if isinstance(test, unittest.TestSuite):
                collect(test)
            elif type(test).__module__ == "unittest.loader":  # the module could not be imported
                found[test.id().rsplit(".", 1)[-1]] += 1
            else:
                found[f"{type(test).__module__}.{type(test).__qualname__}"] += 1

    collect(unittest.defaultTestLoader.loadTestsFromNames(names))
    return [name for name, _ in found.most_common()]


def run(name: str) -> tuple[str, bool, float, str]:
    env = {key: value for key, value in os.environ.items() if key not in OWN}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(SOURCE), env.get("PYTHONPATH", "")]))
    command = [sys.executable, "-W", "error::ResourceWarning", "-m", "unittest", "-v", name]
    begun = time.monotonic()
    try:
        done = subprocess.run(command, cwd=HERE, env=env, capture_output=True, text=True, encoding="utf-8", timeout=LIMIT)
        ok, text = done.returncode == 0, done.stderr + done.stdout
    except subprocess.TimeoutExpired as error:
        said = error.stderr or ""  # bytes or text, depending on the system
        ok, text = False, f"stopped after {LIMIT:.0f} s\n{said if isinstance(said, str) else said.decode('utf-8', 'replace')}"
    return name, ok, time.monotonic() - begun, text


def main() -> int:
    sys.path[:0] = [str(SOURCE), str(HERE)]
    import support

    os.environ["LANECREW_TEST_TEMPLATE"] = str(support.template())  # made once, for all of them
    wanted = classes(sys.argv[1:] or sorted(path.stem for path in HERE.glob("test_*.py")))
    begun, tests, failed = time.monotonic(), 0, []
    with ThreadPoolExecutor(max_workers=max(2, (os.cpu_count() or 2) * 3 // 4)) as pool:
        for name, ok, seconds, text in pool.map(run, wanted):
            ran = next((int(line.split()[1]) for line in text.splitlines() if line.startswith("Ran ")), 0)
            tests += ran
            print(f"{'ok  ' if ok else 'FAIL'} {name}: {ran} tests, {seconds:.0f} s", flush=True)
            if not ok:
                failed.append(name)
                print("\n".join(line for line in text.rstrip().splitlines() if not line.endswith("... ok")), flush=True)
    print(f"\n{tests} tests in {len(wanted)} classes, {time.monotonic() - begun:.0f} s.", f"FAILED: {failed}" if failed else "All passed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
