# Commands

`lane -h` lists the commands, and `lane <command> -h` explains one. Sessions learn what they need from
`lane guide worker` and `lane guide orchestrator`; this page is for looking something up.

Exit codes: `0` done, `1` something failed (a red gate, for example), `2` refused, with the reason, `3` this session does not
hold that lane (any more), `75` nothing yet: a wait with `--for` reached its limit.

Most worker commands act for the lane that the session holds. In a plain terminal, where there is no session, name the lane with
`--lane <lane>`.

## Setting up

| Command | Does |
|---|---|
| `lane init` | Writes `lanecrew.toml` with a guess for your project, and `lanecrew-rules.md` for its rules. Makes the state folder, installs the Git pre-push hook. Never overwrites anything. |
| `lane assess` | Tries whether several lanes could work in this project: setup and gate in one new copy, once more with broken code, and in two copies at the same time. Says what to put right, with exit code `1`. `--setup "<command>"` and `--gate "<command>"` try other commands than those in `lanecrew.toml`. It also works before `lane init`, and changes nothing: what stays is `.lanecrew` with the logs, which Git ignores. |
| `lane doctor` | Checks Git, `gh`, the main branch, the gate command, the workflows, the hooks and the conductor. |
| `lane demo` | Runs a small batch in a throwaway repository, with scripts in the place of Claude. `--keep` leaves the folder there. |
| `lane guide [worker\|orchestrator\|tester\|questions\|setup]` | Prints how that role works, how to ask a question, or how to set up a project. |
| `lane prompt [worker\|orchestrator]` | Prints what to paste into a new session. `--lane <lane>` names the lane it should wait for. |

## The orchestrator, or you

| Command | Does |
|---|---|
| `lane check` | Finds mistakes and gaps in the plan and the briefs, and says what each lane would wait for. |
| `lane start` | Starts the batch in `plan.toml`. The session that runs it is the orchestrator. |
| `lane orchestrate` | Makes this session the orchestrator of the running batch. |
| `lane status` | Shows every lane and what it waits for. `--json` prints the same as data, for tools of your own. |
| `lane show <lane>` | Shows one lane for someone who judges the work: its brief, what it changed, its review, what its tester found, and its pull request with the evidence. |
| `lane inbox` | Shows what needs the orchestrator, and what has landed since the last time. `--wait` ends when something new comes in; run it in the background. `--for <minutes>` limits the wait. |
| `lane ack [number ...]` | Marks events as handled. Without numbers: all that were shown. |
| `lane tell <lane> "<text>"` | Sends a message to a lane. Its session gets it after its next tool call, or when it starts. |
| `lane answer <number> "<text>"` | Answers a question, in words or with the number of an option. A lane that stopped for it goes on. |
| `lane pass <checkpoint> "<what you checked>"` | Lets the lanes behind a checkpoint start. |
| `lane approve <lane> "<why>"` | Allows the lane's present changes to protected files, which are not pushed before. A later change to them needs a new approval. |
| `lane hold <lane\|all> "<why>"` | Keeps a lane, or all of them, from starting. What is being worked on goes on. |
| `lane unhold <lane\|all>` | Ends a hold. |
| `lane cap <number>` | Changes how many lanes work at the same time. |
| `lane resume <lane> "<what to do>"` | Sends a paused or queued lane back to work. |
| `lane abandon <lane> "<why>"` | Gives the lane of a session that is gone to another one. The old session is refused from then on. |
| `lane log [lane]` | Shows what happened, a line for each thing. With a lane: only what is about it, and long texts in full. `-n <number>` for more. |
| `lane cleanup [lane ...]` | Removes worktrees and branches of lanes that landed. Never one with work that is not on the main branch. |
| `lane close --measured "<result>"` | Ends the batch: writes a summary and a log, archives the state, cleans up. `--force` closes although lanes are open. |

## A worker

| Command | Does |
|---|---|
| `lane work` | Waits for a lane, or for news of yours. Run it in the background: it ends when there is something to do. `--model <model>` and `--effort <level>` say what this session is (once is enough), `--lane <lane>` waits for one lane only, `--for <minutes>` limits the wait. |
| `lane claim` | Takes the offered lane: makes the worktree, prints the brief and the messages. |
| `lane next` | Says where this session stands and what to do now. |
| `lane setup` | Runs the project's setup command in the lane's worktree. |
| `lane run -- <command>` | Runs a long command in the lane's worktree: it takes its turn, writes to a log and answers in one line. `--no-lock` does not take turns, `--timeout <minutes>` ends it. |
| `lane serve -- <command>` | Runs the lane's app on [port numbers of its own](web-apps.md), for example `lane serve -- npm run dev`. Run it in the background. It does not take turns, and ends by itself when the session lets go of the lane. A person can look at the app of a lane that somebody works on with `--lane <lane>`. |
| `lane gate` | Tests the last commit with the project's gate command, and keeps a receipt for exactly that commit. |
| `lane reviewed --by <who> --commit <commit> --findings <n> --fixed <n>` | Records who has read which commit. Later changes of up to 30 lines need no new review, except in files that are named as risky. `--notes "<why>"` when not everything was fixed. |
| `lane qa design` | For a lane with [a tester](how-it-works.md#an-independent-tester): prints what to give to a new agent that writes the tests before there is any code. `--names "<names>"` tells it what new functions or commands will be called. |
| `lane qa verify` | Prints what to give to a new agent that checks the finished work, once the gate has passed. |
| `lane qa amend "<why>"` | Prints what to give to an agent that decides whether one of these tests is wrong, and changes it. |
| `lane qa done` | The tester's own last step: checks its report, runs its tests, and lists what is missing. `--because "<what is missing>"` says why new tests fail, after it has seen how. |
| `lane pr` | Pushes the branch and opens or updates the pull request. A new one needs `--title "<title>"` and `--body-file <file>` (`-` reads the description from standard input). |
| `lane queue` | Lists what is still missing, or hands the pull request to the queue and ends the session's hold on the lane. |
| `lane ask "<question>"` | Asks the person in charge. `--option "<answer>"`, repeated, `--recommend "<which and why>"`, `--blocks "<what waits>"`, and `--pause` when nothing can go on without the answer. |
| `lane pause "<why>"` | Stops, and frees the place for another lane. The lane goes on when its open question is answered, or when the orchestrator resumes it. |
| `lane handover "<why>"` | Gives the lane to a fresh session. Needs notes in `.lanecrew/notes/<lane>.md` from this session. |
| `lane takeover <lane> "<why>"` | Continues a lane whose session is gone, in this session. `--force` when it seems to be alive. |

## Landing

| Command | Does |
|---|---|
| `lane conductor` | Keeps the batch moving and lands its work, until you stop it. `--once` makes a single pass, `--interval <seconds>` changes the pause between passes. |
| `lane mq` | Shows the queue. |
| `lane mq pause --why "<why>"`, `lane mq resume` | Stops landing, and goes on. |
| `lane mq add <number>` | Puts any pull request into the queue as it is now. `--commit <commit>`: only if that is its last commit, because it is the one you have read. |
| `lane mq drop <number> --why "<why>"` | Takes a pull request out of the queue. |
| `lane mq first <number>` | Tests a queued pull request next, and by itself. For the one that repairs a broken main branch. |

`lane hook <name>` is what the Claude Code plugin and the Git hook call. It is not for people.
