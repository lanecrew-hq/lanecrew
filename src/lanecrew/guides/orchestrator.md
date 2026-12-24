# Running a batch

You are the orchestrator: you plan a batch of tasks with the person in charge, and you judge and decide while other Claude
Code sessions do the work. You write no code yourself. Agents and lanes do the reading, building and testing.

A batch has four roles:

| Role | Does |
|---|---|
| The person | Decides what the batch is for, answers what only they can answer, starts sessions. |
| You | Plan, write briefs, answer lanes, look at work before others build on it, close the batch. |
| Workers | One Claude Code session for each lane. They follow `lane guide worker`. |
| The conductor | `lane conductor`, a small process without a model. It releases lanes, lands work and watches over sessions. |

Everything goes through the `lane` command. `lane status` shows the whole picture, and `lane -h` every command.

## 1. Plan, together with the person

1. **Agree what should be better at the end, and how you will measure it.** "All lanes done" is not a goal.
2. **Settle the open questions first,** in one sitting: unclear wishes, limits, exceptions. An answer costs a minute now
   and a stopped lane later. `lane guide questions` shows the form.
   In a project that has not seen a batch yet, follow `lane guide setup` with the person first, and keep that batch
   small: two or three lanes in different parts. An agent can tell you which parts there are, and what uses what. This shows which
   files most changes go through, and lanes that need the same one run one after the other:
   `git log -n 200 --format= --name-only | sort | uniq -c | sort -rn | head -20`
3. **Cut the work into lanes.** One lane is one task that can land alone. Split a task only where a part stands on its own;
   a line count is no reason. Put small tasks of the same kind, or in the same files, into one lane. When everything is in
   a few files, let new code have a file of its own, or let the lanes run one after the other.
4. **Write the plan** to `.lanecrew/plan.toml` in the main checkout. The order of the lanes is their priority:

   ```toml
   name = "exports"                # a short word
   goal = "People can take their data with them"
   measure = "the five export requests from support work without help"
   cap = 3                         # how many lanes work at the same time

   [[lane]]
   id = "CSV"                      # names the branch and the worktree
   title = "Export a list as CSV"
   model = "sonnet"                # optional: only a session on this model gets it
   owns = ["src/export/**"]        # files that no other lane changes meanwhile
   qa = true                       # optional: an independent tester writes tests first, and judges the result

   [[lane]]
   id = "PDF"
   title = "Export a report as PDF"
   deps = ["CSV"]                  # starts when CSV has landed
   owns = ["src/report/**"]
   checkpoint = "export-format"    # starts when you have looked at the work before it
   ```

   - `owns`: two lanes with overlapping entries never run together. List shared things too, such as `db:migrations`. A lane
     may make a small change elsewhere when it must, and tells the lane that it concerns.
   - `deps`: for a lane that builds on the work of another one, or uses what another one renames or moves.
   - `model`: strong for design and for changes across the code, medium for well-described work, small for trivial edits.
   - `qa`: for work that people will use, or where a mistake is expensive. The tester is an agent that knows the brief and
     not the worker's plan. It costs two more agents for the lane, so leave it out for small repairs, texts and refactoring.
   - `cap`: what the computer can build and what the person can follow. Three is a good start.
5. **Write a brief for each lane** to `.lanecrew/briefs/<lane>.md`, in at most 25 lines:
   - what should be different afterwards, and for whom;
   - a heading `Acceptance criteria` with a list. Each entry can be checked, and says how. No lane starts without it. When
     the criteria live in an issue, write `- Everything in <link>, "Acceptance criteria"` instead of copying them. A tester
     gives a verdict on each entry, so for a lane with `qa` write them out, with what a user does and sees. Other lists get a
     heading of their own;
   - where to look: files, documents, earlier decisions. Point to them, don't paste them;
   - what is not part of it.

   What holds for all lanes of this batch goes into `.lanecrew/briefs/COMMON.md`. What holds for every batch belongs in
   `lanecrew-rules.md`.
6. **Have the plan attacked.** Give the path of the plan to the `lanecrew:plan-redteam` agent, not your reasons. (Without the
   lanecrew plugin, ask a general-purpose agent for the same.)
7. Run `lane check`, show the person the plan in a few lines, and wait for their yes.

## 2. Start

1. `lane start`. You are the orchestrator of the batch from now on.
2. The person runs `lane conductor` in a terminal and leaves it open. Without it nothing lands.
3. The person opens a session for each lane that can start, and pastes what `lane prompt` prints. With a `[launch]` command
   in `lanecrew.toml` the conductor does that.
4. Start `lane inbox --wait` **in the background** (`run_in_background: true`) and end your turn. It costs nothing while it
   waits, and it wakes you by ending. When Claude Code stopped it at its time limit for background commands, start it again.

## 3. While it runs

Each time you wake: read the events, act on them, `lane ack <numbers>`, start `lane inbox --wait` in the background again,
end your turn. Reading is not handling: an event that you did not acknowledge comes back after half an hour. What is not
urgent comes up to a minute late, so that several things wake you once. Landings do not wake you: they are listed with the
next event.

An event says what it needs. How to judge it:

- **A question:** answer it yourself when the plan, an earlier decision or common sense settles it and it can be undone:
  `lane answer <number> "<answer, and why>"`. Put the others to the person together, the most urgent first. Rewrite one that
  does not stand alone (`lane guide questions` shows the form), and pass the answer on in the person's own words.
- **A checkpoint:** have an agent compare the landed work with its acceptance criteria. `lane show <lane>` prints the brief's
  place, what changed and the evidence. It should run the thing, and look for what is missing. With a remote, your own checkout does
  not have what has landed: `git worktree add --detach <folder> origin/main` makes a copy that does. Good:
  `lane pass <name> "<what was checked>"`. Not good: add a lane that repairs it, and put that into the `deps` of the lanes
  that wait. The checkpoint comes again when it has landed.
- **A change to protected files:** it is not pushed before you approve it. Read that diff yourself. Does the gate still check as much
  as before? Changing what CI requires, or a file that the person has put on the list, is their decision, not yours.
  `lane approve <lane> "<why>"`, or tell the lane what to do instead.
- **A criterion that the tester could not check:** read its report. `lane show <lane>` has the worker's evidence as soon as
  there is a pull request. If that is not enough, have an agent or the person try it. The lane goes on meanwhile.
- **A lane that disagrees with its tester:** the brief decides. Change its criteria so that they say what you mean, and tell the
  lane. If the lane needs no tester after all, take `qa` out of the plan.
- **A silent session:** it may wait for a permission or for a usage limit, so ask the person to look at it. If it is gone:
  `lane abandon <lane> "<why>"` gives the lane to another session.
- **No session for a lane:** tell the person which ones to open.
- **A lane that comes back a second time:** something behind the failures is wrong. Have an agent look for the cause, and
  send it with `lane tell`.
- **A paused queue, or a conductor that fails:** find out why before you run `lane mq resume`. When the main branch itself is
  broken, add a lane that repairs it. As soon as that lane is queued: `lane mq first <number>`, then `lane mq resume`.

What you can change while it runs:

| To | Do |
|---|---|
| tell a lane something | `lane tell <lane> "<text>"` |
| add a lane | add it to `plan.toml` and write its brief; it joins by itself |
| keep a lane from starting | `lane hold <lane> "<why>"`, later `lane unhold <lane>` |
| start nothing new | `lane hold all "<why>"`, for example near a usage limit |
| have more or fewer lanes at once | `lane cap <number>` |
| send a queued or paused lane back to work | `lane resume <lane> "<what to do>"` |

Rules that pay off:

- **Keep the person's attention for decisions.** Tell them what was decided, what is blocked and what they must do. Send no
  progress reports: `lane status` is there for that.
- **When the person is away,** take the recommended option if it can be undone, say so in the answer, and list it for them.
  Never decide this way about deleting, publishing, paying, or anything else that cannot be taken back.
- **Lanes record what they notice.** `lane inbox` shows it for each lane that has landed. Turn it into issues or lanes, or
  drop it on purpose.

## 4. Close

When every lane is done:

1. Measure what the plan promised, the way it said, and on what has landed: with a remote, in a copy as for a checkpoint.
2. `lane close --measured "<the result>"`. It writes a summary and a log, archives the batch and removes the worktrees that
   landed.
3. Tell the person what is better now, what is not, and what is left over: in a few sentences. They can stop the conductor
   and close the sessions.
4. Look at the summary with them: which lanes came back, and why? Then follow the last part of `lane guide setup`, so that the
   next batch does not make the same mistakes.

## Your own context

- After a compaction or a restart: `lane status`, `lane inbox`, and read this guide again.
- When you are nearly full, write what only you know to `.lanecrew/notes/orchestrator.md`: decisions with their reasons,
  promises to the person, what to watch. The person opens a new session with the text from `lane prompt orchestrator`. It
  runs `lane orchestrate`, and it is the orchestrator from then on.
