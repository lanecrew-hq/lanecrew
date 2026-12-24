"""Texts: reading them, and numbers, longer texts and the history for messages."""

import time
from pathlib import Path


def read(path: Path, errors: str = "replace") -> str:
    """A file that a person or an agent wrote. Windows PowerShell puts a byte order mark in front of UTF-8, or writes UTF-16."""
    data = path.read_bytes()
    text = data.decode("utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig", errors)
    return text.replace("\r\n", "\n")


def count(number: int, thing: str) -> str:
    """For example "1 lane" or "3 lanes"."""
    return f"{number} {thing}" + ("" if number == 1 else "s")


def hang(text: str, width: int) -> str:
    """The text with every line after the first one moved to the right, so that they stand under it."""
    first, *rest = text.split("\n")
    return "\n".join([first, *(" " * width + line if line.strip() else "" for line in rest)])


def history_line(row, full: bool = False) -> str:
    """One line for one thing that happened. A question or a message can be longer: `full` shows all of it."""
    at = time.strftime("%m-%d %H:%M:%S", time.localtime(row["at"]))
    text, _, more = row["text"].partition("\n")
    if more:
        text = hang(row["text"], len(at) + 2) if full else f"{text} [...]"
    return f"{at}  {row['lane'] + ': ' if row['lane'] else ''}{text}"


def span(seconds: float) -> str:
    """A length of time, as short as it is still useful."""
    minutes = int(max(0, seconds) // 60)
    if minutes < 1:
        return f"{int(max(0, seconds))} s"
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h" if hours else f"{days} d"
