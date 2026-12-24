"""Did this change make the gate pass by weakening it?

Agents under pressure to get to green sometimes skip a test, delete an assertion or silence a warning. These checks do not
judge that; they find the places, so the pull request has to say why ("Gate integrity: ...").
"""

from __future__ import annotations

import re
from collections import Counter
from fnmatch import fnmatch

from .repo import Repo

SLACK = 30  # lines that a change may move after somebody has looked at it, and still count as looked at
TEST_PATH = re.compile(r"(^|/)(tests?|specs?|e2e|__tests__)/|(^|/)test_[^/]*$|[._-](test|spec)s?\.[^/]+$|Tests?\.\w+$")
CHECK = re.compile(
    r"\bassert\w*\b|\bexpect\s*\(|\bshould\b|\bdef test_|\b(it|test)\s*\(|#\[(\w+::)?test\]|\bfunc Test|@Test\b|\bt\.(Error|Fatal)"
)
COMMENT = re.compile(r"\s*(#(?!\[)|//|/\*|\*|--|<!--)")  # an assertion in one checks nothing; "#[test]" is none
ESCAPE = re.compile(
    r"\b(it|test|describe|context|suite|specify|bench)\.(skip|only|todo|fixme)\b|\b(xit|xtest|xdescribe|fit|fdescribe)\s*\("
    r"|@(pytest\.mark|unittest)\.(skip|xfail|expectedFailure)|\bpytest\.(skip|xfail)\(|\bskipTest\(|\bSkipTest\b"
    r"|@(Disabled|Ignore)\b|#\[ignore|#!?\[allow\(|\bt\.Skip\w*\(|eslint-disable|@ts-(ignore|nocheck|expect-error)"
    r"|#\s*type:\s*ignore|#\s*noqa|pragma:\s*no cover|\bNOLINT|nolint:"
)
ESCAPE_IN_TESTS = re.compile(r"\.(skip|only|todo|fixme)\b\s*\(")  # elsewhere that is ordinary code: rows.skip(20)
PROSE = (".md", ".rst", ".txt", ".adoc")


def matches(path: str, patterns) -> bool:
    """Whether a path fits one of the globs. "docs/**" is everything below docs; "*.md" fits in any folder."""
    name = path.rsplit("/", 1)[-1]
    return any(fnmatch(path, pattern) or ("/" not in pattern and fnmatch(name, pattern)) for pattern in patterns)


def changed_lines(diff: str):
    """(path, "+" or "-", line number, text) for every changed line of a unified diff made with --unified=0."""
    path = before = ""
    old = new = 0
    gone = came = 0  # lines of this hunk still to come; only outside a hunk is "--- " a file name and not a deleted "-- "
    for line in diff.split("\n"):
        if gone and line.startswith("-"):
            yield path, "-", old, line[1:]
            old, gone = old + 1, gone - 1
        elif came and line.startswith("+"):
            yield path, "+", new, line[1:]
            new, came = new + 1, came - 1
        elif line.startswith("--- "):
            before = line[6:].rstrip("\t")
        elif line.startswith("+++ "):
            path = before if line == "+++ /dev/null" else line[6:].rstrip("\t")
        elif spots := re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line):
            old, new = int(spots[1]), int(spots[3])
            gone, came = int(spots[2] or 1), int(spots[4] or 1)


def weakened(diff: str, statuses: dict[str, str]) -> list[str]:
    """Places where a change may have weakened the checks: new skips and silencers, fewer assertions, deleted tests."""
    found = [f"{path}: test file deleted" for path, status in statuses.items() if status == "D" and TEST_PATH.search(path)]
    balance: Counter = Counter()
    for path, sign, number, text in changed_lines(diff):
        if path.endswith(PROSE) or statuses.get(path) == "D":
            continue
        in_tests = TEST_PATH.search(path)
        if sign == "+" and (ESCAPE.search(text) or (in_tests and ESCAPE_IN_TESTS.search(text))):
            found.append(f"{path}:{number}: {text.strip()[:100]}")
        if in_tests and CHECK.search(text) and not COMMENT.match(text):
            balance[path] += 1 if sign == "+" else -1
    found += [f"{path}: {-count} fewer assertions or tests than before" for path, count in balance.items() if count < 0]
    return found


def own_lines(diff: str, ignore) -> Counter:
    """A change as a bag of lines, to measure how much it moved since a review, whatever main did meanwhile."""
    return Counter((path, sign, text) for path, sign, _, text in changed_lines(diff) if not matches(path, ignore))


def moved(before: Counter, after: Counter) -> int:
    return sum((before - after).values()) + sum((after - before).values())


def moved_since(repo: Repo, then: str, now: str, ignore=()) -> bool:
    """Whether a lane's change is not the one any more that somebody has looked at in an earlier commit."""
    if then == now:
        return False
    if not repo.rev(then):  # the branch was rebased, and Git has cleaned up since
        return True
    before, after = (own_lines(repo.diff(repo.main_ref, commit), ignore) for commit in (then, now))
    return moved(before, after) > SLACK
