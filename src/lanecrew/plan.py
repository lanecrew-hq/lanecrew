"""The plan: which lanes a batch has, what each depends on and which files it owns.

`.lanecrew/plan.toml` is written by you or by the orchestrator session and only ever read here. Each lane also has a
brief, `.lanecrew/briefs/<LANE>.md`, that says what to do and how to tell it is done.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .errors import LaneError
from .words import read

FILE = "plan.toml"
LANE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")
LANE_KEYS = {"id", "title", "model", "effort", "deps", "owns", "checkpoint", "qa"}
PLAN_KEYS = {"name", "goal", "measure", "cap", "lane"}
FAMILIES = ("opus", "sonnet", "haiku", "fable")


@dataclass(frozen=True)
class Lane:
    id: str
    title: str = ""
    model: str = ""
    effort: str = ""
    deps: tuple[str, ...] = ()
    owns: tuple[str, ...] = ()
    checkpoint: str = ""
    qa: bool = False


@dataclass(frozen=True)
class Plan:
    name: str
    goal: str = ""
    measure: str = ""
    cap: int = 3
    lanes: tuple[Lane, ...] = ()
    errors: tuple[str, ...] = field(default=(), compare=False)

    def lane(self, lane_id: str) -> Lane | None:
        return next((lane for lane in self.lanes if lane.id == lane_id), None)


def load(cfg: Config) -> Plan:
    """Read the plan. A file that is not TOML raises; mistakes inside it are listed in `errors`."""
    path = cfg.path(FILE)
    if not path.is_file():
        raise LaneError(f"There is no plan yet: {path.as_posix()} is missing. `lane guide orchestrator` says how to write one.")
    try:
        return parse(tomllib.loads(read(path, "strict")))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise LaneError(f"{path.as_posix()} cannot be read: {error}") from None


def parse(data: dict) -> Plan:
    errors = [f"unknown setting {key}" for key in data if key not in PLAN_KEYS]
    name = data.get("name", "")
    if not isinstance(name, str) or not LANE_ID.fullmatch(name):
        errors.append("name must be a short word made of letters, digits, dots, dashes and underscores")
        name = "batch"
    cap = data.get("cap", 3)
    if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1:
        errors.append("cap must be a whole number, at least 1")
        cap = 1
    lanes = []
    rows = data.get("lane", [])
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        errors.append("lanes are written as [[lane]] tables")
        rows = []
    for number, row in enumerate(rows, 1):
        lanes.append(_lane(row, number, errors))
    errors += _graph_errors(lanes)
    if not lanes:
        errors.append("the plan has no lanes")
    goal, measure = str(data.get("goal", "")), str(data.get("measure", ""))
    return Plan(name, goal, measure, cap, tuple(lanes), tuple(errors))


def _lane(row: dict, number: int, errors: list[str]) -> Lane:
    lane_id = row.get("id")
    if not isinstance(lane_id, str) or not LANE_ID.fullmatch(lane_id) or lane_id.endswith((".", ".lock")) or ".." in lane_id:
        errors.append(f"lane {number} needs an id of up to 40 letters, digits, dashes, underscores or single dots (it names a branch)")
        lane_id = f"?{number}"
    errors += [f"{lane_id}: unknown setting {key}" for key in row if key not in LANE_KEYS]
    texts = {}
    for key in ("title", "model", "effort", "checkpoint"):
        texts[key] = row.get(key, "")
        if not isinstance(texts[key], str):
            errors.append(f"{lane_id}: {key} must be a string")
            texts[key] = ""
    lists = {}
    for key in ("deps", "owns"):
        lists[key] = row.get(key, [])
        if not isinstance(lists[key], list) or not all(isinstance(item, str) for item in lists[key]):
            errors.append(f"{lane_id}: {key} must be a list of strings")
            lists[key] = []
    if not isinstance(qa := row.get("qa", False), bool):
        errors.append(f"{lane_id}: qa must be true or false")
    return Lane(lane_id, deps=tuple(lists["deps"]), owns=tuple(lists["owns"]), qa=bool(qa), **texts)


def _graph_errors(lanes: list[Lane]) -> list[str]:
    errors, known = [], {}
    for lane in lanes:
        other = known.get(lane.id.lower())
        if other:  # "a" and "A" would share a folder on Windows and macOS
            errors.append(f"{lane.id} is listed twice")
        known[lane.id.lower()] = lane
    ids = {lane.id: lane for lane in lanes}
    for lane in lanes:
        errors += [f"{lane.id}: depends on {dep}, which is not in the plan" for dep in lane.deps if dep not in ids]
    loop = _find_loop(ids)
    if loop:
        errors.append("lanes depend on each other in a circle: " + " -> ".join(loop))
    return errors


def _find_loop(ids: dict[str, Lane]) -> list[str]:
    done: set[str] = set()

    def visit(lane_id: str, trail: list[str]) -> list[str]:
        if lane_id in trail:
            return trail[trail.index(lane_id) :] + [lane_id]
        if lane_id in done or lane_id not in ids:
            return []
        for dep in ids[lane_id].deps:
            if loop := visit(dep, trail + [lane_id]):
                return loop
        done.add(lane_id)
        return []

    for lane_id in ids:
        if loop := visit(lane_id, []):
            return loop
    return []


# ---- who may run together ----------------------------------------------------------------------------------------------


def overlap(a: str, b: str) -> bool:
    """Whether two `owns` entries can name the same thing.

    Entries are paths or globs, compared by the folder in front of the first wildcard, so the answer errs towards yes.
    An entry with a scheme ("db:migrations", "page:123") is not a path and only matches itself.
    """
    if _is_name(a) or _is_name(b):
        return a == b
    first, second = _fixed_part(a), _fixed_part(b)
    shorter, longer = sorted((first, second), key=len)
    return longer[: len(shorter)] == shorter


def _is_name(entry: str) -> bool:
    return bool(re.match(r"[A-Za-z][\w+.-]+:", entry))


def _fixed_part(entry: str) -> list[str]:
    parts = [part for part in entry.replace("\\", "/").lower().split("/") if part not in ("", ".")]
    for index, part in enumerate(parts):
        if any(char in part for char in "*?["):
            return parts[:index]
    return parts


def clash(lane: Lane, others: list[Lane]) -> tuple[str, str] | None:
    """(entry, lane id) of the first thing another lane owns too."""
    for other in others:
        for mine in lane.owns:
            if other.id != lane.id and any(overlap(mine, theirs) for theirs in other.owns):
                return mine, other.id
    return None


def family(model: str) -> str:
    """The model family a name belongs to, so a plan that says "sonnet" matches a worker on any Sonnet."""
    model = model.lower().strip()
    return next((name for name in FAMILIES if name in model), model)


# ---- briefs ------------------------------------------------------------------------------------------------------------


def brief_path(cfg: Config, lane_id: str) -> Path:
    return cfg.path("briefs", f"{lane_id}.md")


def brief_problem(cfg: Config, lane_id: str) -> str:
    """Why a lane's brief is not ready to work from, or "". A lane without a way to tell that it is done never starts."""
    if not brief_path(cfg, lane_id).is_file():
        return "is missing"
    return "" if criteria(cfg, lane_id) else 'has no "Acceptance criteria" heading with a list under it'


def criteria(cfg: Config, lane_id: str) -> list[str]:
    """The acceptance criteria in a lane's brief: each entry of the lists below that heading, with everything that belongs to it."""
    path = brief_path(cfg, lane_id)
    found: list[str] = []
    level = 0  # of that heading, as long as its section goes on
    margin = -1  # where the entries of the present list begin, or -1 between two lists
    fence, gap = "", True
    for line in read(path).expandtabs(4).splitlines() if path.is_file() else ():
        text = line.strip()
        heading = not fence and re.match(r"(#{1,6}) +(.*)", line)
        entry = not fence and re.match(r"( *)(?:[-*+]|\d+[.)]) +(?:\[[ xX]\] +)?(\S.*)", line)
        if heading:
            margin = -1
            if "acceptance criteria" in heading[2].lower():
                level = len(heading[1])
            elif len(heading[1]) <= level:
                level = 0
        elif level and entry and (margin < 0 or len(entry[1]) <= margin):
            margin = len(entry[1])
            found.append(entry[2].rstrip())
        elif level and text and margin >= 0 and (line.startswith(" ") or not gap):
            found[-1] += "\n" + line.rstrip()
        elif text and not fence:
            margin = -1
        if text[:3] in ("```", "~~~") and fence in ("", text[:3]):
            fence = "" if fence else text[:3]
        gap = not text
    return found


def warnings(cfg: Config, plan: Plan) -> list[str]:
    """Things that do not stop a batch but usually mean the plan is not finished."""
    found = []
    if not plan.goal or not plan.measure:
        found.append("the plan has no goal and measure: say what should be better when it is done, and how you will tell")
    for lane in plan.lanes:
        if problem := brief_problem(cfg, lane.id):
            found.append(f"{lane.id}: its brief {problem} ({brief_path(cfg, lane.id).as_posix()})")
        if not lane.owns:
            found.append(f"{lane.id} owns no files, so nothing keeps two lanes from editing the same ones")
    for first, second in _parallel_pairs(plan):
        if entry := clash(first, [second]):
            found.append(f"{first.id} and {second.id} both own {entry[0]}: they will run one after the other")
    return found


def _parallel_pairs(plan: Plan):
    """Pairs of lanes where neither waits for the other."""
    ids = {lane.id: lane for lane in plan.lanes}

    def needs(lane: Lane, target: str, seen: set[str]) -> bool:
        for dep in lane.deps:
            if dep == target:
                return True
            if dep in ids and dep not in seen:
                seen.add(dep)
                if needs(ids[dep], target, seen):
                    return True
        return False

    for index, first in enumerate(plan.lanes):
        for second in plan.lanes[index + 1 :]:
            if not needs(first, second.id, set()) and not needs(second, first.id, set()):
                yield first, second
