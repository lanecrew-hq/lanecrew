# Design notes

Why lanecrew is the way it is, for people who want to change it. Each note was a mistake first.

**Rules live in commands, not in prompts.** A rule in a prompt is forgotten after a compaction, and read again at full price by every
session. A command that refuses, and says what to do instead, is never forgotten and costs one line. The guides hold only what a
command cannot check.

**Receipts, not reports.** A session that says "all tests pass" often means a commit from an hour ago, or half of the tests. A receipt
belongs to one commit. Nothing downstream asks a session whether something is true.

**Whoever tests does not know the plan.** The tests that a worker writes check what it has built, and an agent that has read the plan
looks where the plan looks. So a command makes the text for the tester, from the brief and with no room for the worker's view. And
because agents are quick to say that a test "fails as expected", lanecrew runs it and shows how it fails.

**All problems at once.** A check that stops at the first problem costs a whole round of build and test for each one. `lane queue` lists
everything that is missing.

**One database, no files to keep in step.** Leases, locks, inboxes and state in separate files need code for every way in which two
processes can meet, and for every place where one can die. SQLite brings transactions, and a dead process holds no lock. Anything that
two processes might do at once happens inside `Store.tx()`.

**A run number instead of a name.** Sessions come back from the dead: after a usage limit, a closed laptop, a permission prompt that
someone answers the next morning. If the lane only knew "session 4 has it", session 4 would go on. Each release is a new run, and only
the latest one may act.

**Reading is not handling.** An orchestrator that dies between reading its inbox and acting on it must not lose the event. So reading
leases an event, and `lane ack` closes it.

**Only one process writes to the main branch.** When sessions merge by themselves, each merge makes the tests of all the others out of
date. The queue is the only one that lands, and it lands exactly the commit that was tested. That is why it moves the main branch
itself, with a plain fast-forward push that fails if the branch has moved, instead of pressing the merge button.

**Measured, not marked.** `lane assess` runs the project's own commands and says what happened. A mark such as 74 out of 100 would look
exact and mean nothing. It also breaks the code on purpose, because the worst gate is one that is always green: with a shared Python
environment, for example, every lane may test the main checkout and not itself.

**Look twice before you blame.** A pull request that fails on top of the main branch may be innocent: the main branch itself may be
broken, or CI may be. Sending lanes back for that costs hours of repair where nothing is wrong. So the main branch is tested without it
first.

**What was read is what lands.** A queue that tests "the pull request" tests whatever is on its branch at that moment. A commit that came
after the review, or after the label, would land without anybody having seen it. So the queue remembers the commit that was queued. A
label does not say which commit was read, so for a stranger's branch it is not enough.

**The conductor remembers nothing.** Each pass reads the state and does what can be done now. It can be stopped at any time, or be
started once a minute by a scheduler. What takes long, such as a local gate, runs in a process of its own.

**An app is not a job.** While a `lane run` goes on, its session counts as alive, and will wake up when it ends. An app never ends. With
the same treatment, a dead session would look alive for as long as its app runs, and a session that has only an app in the background
would sleep for ever. So `lane serve` shows no sign of life, and it is the app that ends when the lane does.

**A killed command takes its children along.** Claude Code stops background commands, and nothing can clean up after it was killed. A test
suite would go on for nobody, and an app would hold its port. So Windows gets told to end them together, and elsewhere a small process
waits for that moment.

**Batches are split, not bisected in parallel.** A red batch of three costs one or two more runs. Testing all halves at once would be
faster and would cost more CI minutes, which most people would rather keep.

**The person in charge is the bottleneck.** Questions carry their options, a recommendation and what waits for them, because an answer
from a phone in ten seconds is worth more than a perfect discussion tomorrow. A lane that waits for an answer gives its place to
another one.

**No model decides about landing.** Models write, review and judge; whether something lands follows from exit codes.

**Standard library only.** The hooks run after every tool call, on other people's computers. There is nothing to install, to update or to
break.

## What was left out on purpose

- **Issue trackers.** Briefs can point to issues. Moving tickets is the orchestrator's job, with whatever tools it has.
- **A user interface.** `lane status --json` has everything that one would need.
- **Pacing by usage limits.** Plans and limits change too often. `lane hold all` and `lane cap` are the levers.
- **Several repositories in one batch, and several computers.** One state file on one local disk keeps it simple.

## Where things are

| Module | Job |
|---|---|
| `cli.py`, `hooks.py` | The two ways in: people and sessions, Claude Code and Git. |
| `store.py` | The database. |
| `plan.py`, `config.py` | Reading `plan.toml` and `lanecrew.toml`, with errors that help. |
| `scheduler.py` | Which lane starts next. `decide` is a pure function. |
| `lanes.py` | The states of a lane, runs, and who may act. |
| `worker.py`, `orchestrator.py` | What the two kinds of session do. |
| `inbox.py` | Events, messages, questions. |
| `jobs.py` | Long commands: turns, logs, time limits, receipts. |
| `leash.py`, `ports.py` | A command ends when its `lane` process is killed; port numbers for every lane. |
| `qa.py` | The independent tester: what it is given, and what its report has to show. |
| `pulls.py`, `integrity.py` | Is it ready for the queue? Were the checks weakened? |
| `mergequeue.py`, `forge.py`, `repo.py` | The queue; GitHub or the local list; Git. |
| `conductor.py` | The loop that calls the others. |
| `project.py`, `assess.py`, `demo.py` | `lane init` and `lane doctor`, `lane assess`, `lane demo`. |
