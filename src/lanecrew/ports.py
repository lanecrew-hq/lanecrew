"""Port numbers for every lane, so that several copies of an app can run on one computer at the same time.

Without them, the second copy does not start. Or it does something worse: it takes another number without a word, and then
the tests of one lane open the app of another one, and pass.
"""

from __future__ import annotations

import errno
import os

from .config import PORTS_EACH, Config
from .errors import LaneError
from .lanes import DONE
from .store import Store

HIGHEST = 65535
QUEUE = ".queue"  # the numbers for the queue's own test. No lane can have this name


def of(cfg: Config, store: Store, owner: str) -> dict[str, str]:
    """The numbers of a lane, by the names of their variables. It keeps them until it has landed."""
    if not cfg.ports.names:
        return {}
    with store.tx():
        given = store.get("ports", {})
        if given.get(owner, 0) < cfg.ports.first:  # it has none yet, or the setting has changed
            using = {QUEUE, *(row["id"] for row in store.all("SELECT id FROM lanes WHERE state != ?", DONE))}
            others = {name: start for name, start in given.items() if name in using and name != owner}
            given = {**others, owner: _free(cfg.ports.first, list(others.values()))}
            store.set("ports", given)
    return _named(cfg, given[owner])


def spare(cfg: Config, store: Store, copies: int) -> list[dict[str, str]]:
    """Numbers that nobody else has now, for each of so many copies that are soon gone again. Nobody remembers them."""
    if not cfg.ports.names:
        return [{}] * copies
    given = list(store.get("ports", {}).values())
    for _ in range(copies):
        given.append(_free(cfg.ports.first, given))
    return [_named(cfg, start) for start in given[-copies:]]


def _named(cfg: Config, start: int) -> dict[str, str]:
    return {name: str(start + place) for place, name in enumerate(cfg.ports.names)}


def _free(first: int, given: list[int]) -> int:
    """The first of ten numbers in a row that no other lane has and no program uses."""
    for start in range(first, HIGHEST - PORTS_EACH + 2, PORTS_EACH):
        if all(abs(start - other) >= PORTS_EACH for other in given):
            if not any(taken(port) for port in range(start, start + PORTS_EACH)):
                return start
    raise LaneError(f"There are no {PORTS_EACH} free port numbers in a row from {first} on. Set [ports] first to a lower number.")


def text(cfg: Config, store: Store, lane: str) -> str:
    """A lane's numbers for people and sessions, or "". It says which of them a program uses at this moment."""
    numbers = of(cfg, store, lane).items()
    return ", ".join(f"{name}={number}{' (in use now)' if taken(int(number)) else ''}" for name, number in numbers)


def taken(port: int) -> bool:
    """Whether a program listens on this port, at any of this computer's addresses.

    Nobody is asked: connecting to a port where nothing listens takes half a second on Windows.
    """
    import socket  # slow to load, and the hooks load this module after every tool call

    six, four = socket.AF_INET6, socket.AF_INET
    # On a Mac, a server at one address does not keep another one from taking the port at all of them, so both are tried.
    for family, address in ((six, "::"), (four, "0.0.0.0"), (six, "::1"), (four, "127.0.0.1")):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as probe:
                if family == six:
                    probe.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                if os.name == "nt":  # otherwise Windows lets two programs share a port
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                else:  # otherwise a port counts as taken for a minute after its server has ended
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind((address, port))
        except OSError as error:  # anything else means that this computer does not have this kind of address
            if error.errno in (errno.EADDRINUSE, errno.EACCES):
                return True
    return False
