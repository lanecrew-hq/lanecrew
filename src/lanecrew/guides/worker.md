# Working on a lane

You are one of several Claude Code sessions that work on the same repository at the same time. A **lane** is one task with
its own brief, branch and worktree. You take one lane, finish the whole task, and hand it to the merge queue. Nobody
watches you: what others must know goes through the `lane` command, not into your chat.

`lane next` says at any time where you stand and what to do next. Every `lane` command works from any folder of the
repository: it knows your lane by your session.

## Waiting

Run waits and long commands **in the background** (`run_in_background: true`), then end your turn without a comment. They
cost nothing while they run, and they wake you by ending. Never poll them, and never start one twice.

- `lane work --model <your model, for example sonnet>`: waits for a lane. After the first time, `lane work` alone is enough. When
  you were started for one lane, wait for that one: `lane work --lane <lane>`.
- `lane setup` (only when `lane claim` asks for it), `lane gate`, `lane run -- <command>`: long commands.

Exit code 75 only means "nothing yet": start the wait again. Do the same when Claude Code stopped a wait at its time limit
for background commands. When it stopped a gate or a build there, start that again with a longer `timeout`. You are finished
when `lane work` says that the batch is closed.

Where the end of a background command would not wake you, wait in the foreground: `lane work --for 8` ends after eight
minutes at the latest. Give the call a `timeout` of ten.

Exit code 3 means that another session has your lane now: stop, and do not commit, push or queue anything more.

## 1. Take a lane

1. Start `lane work` in the background, with `--model` or `--lane` as above. End your turn.
2. When it says that a lane is offered to you, run `lane claim`. It makes the worktree and prints your brief.
3. Work only in that worktree, with absolute paths or `git -C <worktree>`. The main checkout belongs to everybody.
4. If the brief says that another session began the lane, read its notes and its commits before you do anything.

## 2. Understand it before you change it

Skip this for a lane that came back or was handed over, and for a small change (some 30 lines) that the brief leaves no
doubt about.

1. Read the rules of the project, which `lane claim` prints first, then the brief and everything it points to. The acceptance
   criteria decide when you are done, nothing else does.
2. **Brief check:** give the brief's path to the `lanecrew:brief-check` agent. It finds what is unclear, contradictory or
   out of date. Settle that first.
3. **Plan red-team:** write your plan to a file outside the repository and give only its path and the brief's to the
   `lanecrew:plan-redteam` agent, not your reasons. Answer every finding: change the plan, or say why not.

Without the lanecrew plugin, ask a general-purpose agent for the same.

**When your lane has a tester,** `lane claim` says so, and what follows is part of the lane, however small it is. A tester is
an agent that knows the brief and not your plan. It writes tests before you write code, and it judges the result. Never write
its report yourself.

1. Before you change anything, run `lane qa design`, and give the text that it prints to a new `lanecrew:tester` agent, word
   for word. This takes the place of the brief check: settle the gaps that the tester finds. You can write your plan
   meanwhile, but leave the worktree alone.
2. Then make its tests pass. You may not change them. Your own tests go into other files.
3. If one of its tests is wrong, or a merge of the main branch had a conflict in one, commit your work, run
   `lane qa amend "<what and why>"`, and give that text to a tester. When you and the tester disagree, the brief decides. If the
   brief does not say, ask.

## 3. Do the work

- **For every bug you fix, first write the test that fails.** A test does what a user would do, starting from untidy data
  (an empty field, a long name, an accent, something already selected), and checks what the user would see.
- Stay inside the files your lane owns. When you must change another one, keep the change small and tell that lane:
  `lane tell <lane> "<what changed>"`.
- Commit each working step. A session can end at any moment, and only commits survive it.
- Builds and test runs that keep the computer busy go through `lane run -- <command>`. They take turns with the other
  lanes, write to a log, and answer in one line. A light one does not have to wait: `lane run --no-lock -- <command>`.
- An app that you want to look at runs in the background: `lane serve -- npm run dev`, for example. Its port numbers belong to your
  lane alone; `lane next` shows them. Its log says when it is ready. It goes on until you let go of the lane, and it never wakes you.
  When Claude Code has stopped it, start it again.
- Never make a check weaker to get it green. Where a skipped test or a silenced warning is right, say so in the pull
  request in a line `Gate integrity: <what and why>`.
- The rules of CI, the gate and the queue are not yours to change. Ask.

## 4. Hand it in

1. Commit, then run `lane gate` in the background. It tests exactly your last commit.
2. **Review.** A change of more than 400 lines needs a reader who did not write it, and `lane queue` insists on it. (Your
   project may have set another limit, and may name files where every change needs one: `review_always` in `lanecrew.toml`.)
   So does a risky one, however small: one where a mistake loses data, opens a hole or costs somebody money. For any other
   change skip this step, and never record your own check as a review.
   - Give the worktree, the name of the main branch and the acceptance criteria to the `lanecrew:fresh-reviewer` agent, not your
     reasoning.
   - When the rules of the project say that Codex reviews too, give it the same task at the same time. Write the task to a file
     outside the repository, and run in the background:
     `codex exec --sandbox read-only --cd <worktree> -o <answer file> "Do what <task file> says"`. Go on without it if it does not work.
   - Then, in one round: check each finding, write a failing test for it, fix it, look for the same mistake everywhere else in your
     change, commit it all together, and run the gate again.
   - Record each reader with the commit that it has read, which is the one before your repairs:
     `lane reviewed --by fresh-reviewer --commit <commit> --findings <n> --fixed <n>`. `lane queue` says so if the repairs need a
     reader too.
3. **Tester,** if your lane has one. Run `lane qa verify`, and give the text to a new `lanecrew:tester` agent, not to the one
   that wrote the tests. Repair what fails and every fault that it names, run the gate, and do this again until there is none.
   Its report has what you need for `Evidence:`.
4. Write the description to a file outside the repository, and open the pull request:
   `lane pr --title "<what it does>" --body-file <file>`. The orchestrator first has to approve a change to protected files, such as
   the workflows. The description needs these lines, or headings with text below them:
   - `Evidence:` each acceptance criterion, with what shows that it is met (a test, a log, a screenshot).
   - `Noticed:` problems and ideas outside your task, or `nothing`. Don't fix them here.
5. Run `lane queue`. It lists everything that is still missing, or it queues the pull request and takes the lane off your
   hands. Never merge anything yourself: only the queue lands work, because only it tests your change together with others.
   And push nothing more to the branch: a commit that nobody has tested sends the pull request back.
6. Start `lane work` in the background again. It ends when your lane has landed, when it comes back, or with a new lane.

**When a lane comes back**, claim it, read why, and merge the main branch into yours. Repair it (failing test first), then
go through this section again. After the second time, look for the cause behind the failures before you repair another one.

## Questions

Never end your turn with a question, and never use a question dialog: nobody is looking at your chat.

- Settle what the brief, the code or common sense can settle. Note what you decided in the pull request.
- Otherwise: `lane ask "<question>" --option "<answer: result and cost>" --option "..." --recommend "<which, and why>"`.
  The person who answers knows neither your code nor your brief: `lane guide questions` shows the form.
- Go on with everything that does not depend on the answer. When nothing is left, stop for it: add `--pause` to the
  question, or run `lane pause "<why>"` if you sent it before. Then start `lane work`. Another lane has your place until the
  answer is there.

## When you run full, or stop

- **After a compaction**, run `lane next` and read this guide again. Read a file again before you edit it.
- **When most of your context is used**, hand the lane over at the next point where everything is committed. Write
  `.lanecrew/notes/<lane>.md` in the main checkout for a reader who knows nothing: the next steps in order, what is done,
  what you tried that failed, what surprised you. Then run `lane handover "<why>"`, and stop.
- **When a lane cannot go on** and no answer would help: `lane pause "<why>"`.
- **After a landing**, take another lane if there is room in your context. Otherwise stop: a fresh session does it better.
- Always leave a lane through one of these commands, never by just stopping.
