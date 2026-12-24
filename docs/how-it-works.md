# How it works

A batch is a handful of tasks that several Claude Code sessions work on at the same time, in one repository. lanecrew does the
part that sessions are bad at: who works on what, who waits for whom, what has really been tested, and what lands in which order.

## The parts

| Part | What it is | What it does |
|---|---|---|
| You | A person | Say what the batch is for, answer questions, open sessions. |
| The orchestrator | One Claude Code session | Plans with you, writes the briefs, answers lanes, looks at work before others build on it. Writes no code. |
| Workers | One Claude Code session for each lane | Take a lane, do the task in a worktree of their own, hand in a pull request. |
| The conductor | `lane conductor`, a small process | Offers lanes to sessions, runs the merge queue, notices silent sessions. Uses no tokens. |
| The state | `.lanecrew/state.db`, a SQLite file | The only memory they share. Everything else can die and be replaced. |

They never talk to each other directly. Each one runs `lane` commands, which read and change the state. That is why a session can
be closed, a computer restarted, and an orchestrator replaced, and the batch goes on.

## The life of a lane

```mermaid
stateDiagram-v2
    [*] --> waiting
    waiting --> released: a session waits, and nothing blocks the lane
    released --> working: lane claim
    released --> waiting: not taken in time
    working --> queued: lane queue
    working --> handover: lane handover, lane abandon
    working --> paused: lane pause, lane ask --pause
    handover --> released
    paused --> resume: lane answer, lane resume
    queued --> resume: the queue sent it back
    resume --> released
    queued --> done: it landed
    done --> [*]
```

**When does a lane start?** When every lane it depends on has landed, its checkpoint is passed, its brief has acceptance criteria,
no lane that is being worked on owns the same files, a place under the cap is free, and a session waits that fits. `lane status`
says for each lane which of these is missing. The order of the plan is the order of priority. Lanes that came back from the queue
go first, because their work is nearly finished and others may build on it.

**Whose lane is it?** Every time a lane is given to a session, that is a new *run*. Only the session of the latest run can act for
the lane; every command checks that. So a session that was given up on and wakes up hours later is told to stop, instead of
overwriting the work of its successor.

## What a wait costs

Nothing. A session that has nothing to do starts `lane work` as a background command and ends its turn. Claude Code wakes a session
when its background command ends, and `lane work` ends when there is something to do. The orchestrator waits the same way with
`lane inbox --wait`. No session polls, and nothing is spent while a test suite runs for half an hour.

In a session that runs without a person, Claude Code may
[stop background commands after 30 minutes](https://code.claude.com/docs/en/tools-reference). The session then starts the wait again,
which costs one short turn.

## What "tested" means

Agents are quick to say that the tests pass. So nothing relies on what a session says:

- **`lane gate`** runs your project's own command on the last commit, and refuses when files are not committed. It keeps a receipt
  for exactly that commit. One more commit, and the receipt does not count any more.
- **`lane queue`** lists at once everything that is missing: a receipt, a review of a large change or of a file that you
  [have named as risky](configuration.md#pull_request), the evidence for the acceptance criteria, a conflict with the main branch. It
  also shows every place where the change may have weakened the checks, such as a skipped test, a removed assertion or a silenced
  warning. Each needs a reason in the pull request.
- **Files that decide what is checked** (the workflows, `lanecrew.toml`, `lanecrew-rules.md`) can only change with the orchestrator's
  approval, given for exactly those contents. Before that, `lane pr` does not even push them, because GitHub runs a workflow as soon as
  it is there.
- **[The merge queue](merge-queue.md)** tests every change together with what lands before it, and the main branch moves to exactly
  the commit that was tested.

## An independent tester

A session that writes both the code and its tests has the same misunderstanding in both, and the tests pass. For a lane where that
matters, write `qa = true` in [the plan](configuration.md#the-plan-plantoml). The lane then has a tester: an agent that reads the
brief, and never the worker's plan.

1. **Before the code,** a tester writes tests for the acceptance criteria, and for what people do that the brief does not mention: an
   empty list, a lost connection, two people at once. lanecrew runs these tests. They have to fail, and the tester has to say that the
   missing work is the only reason.
2. **After the gate,** a second tester checks the finished work. It uses it the way the brief describes, and gives a verdict with
   evidence on every criterion. lanecrew runs the tests again, and does not accept "everything passes" when they fail.
3. **The tests stay the tester's.** When the worker finds one that is wrong, it says why, and a tester decides.

`lane queue` refuses the lane while a criterion fails, when somebody else has changed the tests, and when much of the work, or a
criterion, has changed since the check. What a tester could not check goes to the orchestrator, and does not hold up the lane.

This replaces neither the gate nor the review of a large change: a reviewer reads the code, a tester uses the result. It costs two
more agents for each lane, so leave it out for small repairs, texts and refactoring. And lanecrew cannot see who wrote a report. That
the worker does not write it itself is a rule in its guide, not a lock.

## A second reviewer of another maker

A large change, or one in a file that you have named as risky, needs a reader who did not write it. That is an agent of Claude, and the
author is Claude too, so both can overlook the same thing. A model of another maker overlooks other things. That is why we strongly
recommend Codex as a second reviewer, although lanecrew works without it.

- **What it takes:** the [`codex` command](https://learn.chatgpt.com/docs/codex/cli) on this computer, and an account with OpenAI. Your code
  goes to OpenAI, so it is your decision.
- **How to switch it on:** say yes when `/lanecrew:setup` asks. By hand, write "Codex reviews every change that needs a review" into
  `lanecrew-rules.md`, and allow `Bash(codex exec *)` in [the permissions](configuration.md#permissions-in-claude-code).
- **What happens then:** the worker gives the same commit and the acceptance criteria to both, and to neither its own reasons. Codex
  [can read, and change nothing](https://learn.chatgpt.com/docs/non-interactive-mode). The worker checks what they find, and repairs it in
  one round. `lane show <lane>` says who has read which commit.

## One heavy command at a time

Three test suites at once on one computer are slower than three in a row, and fail in ways that mean nothing. `lane gate`,
`lane run` and local queue checks take turns; `gate.parallel` says how many may run together. Each writes to a log file, and the
session reads one line when it worked and the last lines when it did not. Long output would only fill its context.

An app that a session wants to look at does not take a turn. `lane serve` runs it beside the others, on
[ports of its own](web-apps.md), until the session lets go of the lane.

## What reaches the orchestrator, and you

Whatever needs a decision becomes an event: a question, a checkpoint, a change to protected files, a silent session, a queue that
paused. `lane inbox --wait` wakes the orchestrator for it. Reading an event only borrows it for half an hour. If the orchestrator dies
before it has acted, the event comes back.

Urgent events can also reach you directly, on your phone for example: see [notifications](configuration.md#notifications).

## The Claude Code side

The plugin is small, because the rules live in the `lane` command:

| Hook | What it does for a session that takes part in a batch |
|---|---|
| After every tool call | Notes that the session is alive, and hands it messages that came in. |
| Before `git push`, `gh`, or a merge through an MCP server | Refuses what would go around the queue. |
| When it stops | Reminds it once, if its lane would then stand still with nothing left to wake it. |
| After a compaction or a restart | Tells it what it holds and what comes next. |
| When it waits for a permission | Tells you. |

Every other session passes through untouched. If a hook fails, it writes to `.lanecrew/logs/hooks.log` and lets the session go on.
A hook takes 0.2 to 0.4 seconds, most of it to start.

The plugin also brings four agents (`brief-check`, `plan-redteam`, `tester`, `fresh-reviewer`) that look at work without knowing the
author's reasons, and three skills: two turn a session into the orchestrator or a worker, and one sets lanecrew up for your project.

Without the plugin a batch works too. Messages then reach a session at its next `lane` command, and nobody reminds it.

## What is stored where

Everything of a batch is in `.lanecrew/` in the main checkout, which ignores itself in Git:

| Path | Holds |
|---|---|
| `plan.toml`, `briefs/` | What you and the orchestrator wrote. |
| `notes/` | What the sessions of a lane leave for each other. |
| `qa/` | The reports of the testers. |
| `state.db` | The state of the batch. `lane status --json` prints it for tools of your own. |
| `worktrees/` | One worktree for each lane, unless `project.worktrees` says otherwise. |
| `logs/` | The output of every gate, `lane run`, `lane serve` and local queue check, and of the conductor. |
| `beats/` | When each session was last alive. |
| `archive/` | Closed batches: summary, log, plan, briefs, notes, reports, state. |

lanecrew sends nothing anywhere, except through Git and `gh` to the remote of your repository, and through the `launch` and `notify`
commands that you set.
