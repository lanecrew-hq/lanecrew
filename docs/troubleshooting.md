# When something is stuck

Start with `lane status`: it says for every lane what it waits for. `lane log <lane>` shows how it got there, and `lane doctor` checks
the setup.

## A lane does not start

| `lane status` says | Do |
|---|---|
| after X | Nothing. X has to land first. |
| X works on `src/…` now | Nothing, or narrow what the two lanes own in `plan.toml`. |
| every place is taken | Wait, or `lane cap <number>`. |
| checkpoint X has not been passed | Look at the work before it, then `lane pass X "<what you checked>"`. |
| its brief is missing, or has no "Acceptance criteria" … | Write it: `.lanecrew/briefs/<lane>.md`. |
| held: … | `lane unhold <lane>` |
| needs a session (sonnet) | Open a session with that model and paste what `lane prompt` prints. A session that waits with `--model opus` does not get a lane that asks for sonnet. |

When the conductor should start the sessions and none appears, `.lanecrew/logs/launch.log` has the reason. Often Claude Code was
never told to trust the folder: run `claude` in it once.

## A session does nothing

- **It waits for a permission.** Open it and answer. Then allow that command in
  [the settings](configuration.md#permissions-in-claude-code), so that it does not happen again.
- **It reached a usage limit.** `lane hold all "usage limit"` keeps new lanes from starting. The others go on when the limit is over.
- **It is gone.** `lane abandon <lane> "<why>"` gives the lane to another session. What was committed is still there.
- **It was cleared or restarted and has a new id.** It can take its lane back: `lane takeover <lane> "restarted" --force`.
- **It ended its turn and did not start `lane work`.** Tell it: "Run `lane next`".

## `lane` says "This session no longer holds …" (exit code 3)

Another session has the lane now. This one must stop. If that was a mistake, run `lane takeover <lane> "<why>" --force` in the session
that should have it.

## Nothing lands

- **Is the conductor running?** `lane status` says so if not. Start `lane conductor` in a terminal.
- **Is the queue paused?** `lane mq` shows why. Fix that, then `lane mq resume`.
- **"Does not pass its own checks":** the queue has tested the main branch without any pull request, and it failed. Repair it, by hand or
  with a lane. If a queued pull request does that, put it first: `lane mq first <number>`. Then `lane mq resume`. When it says that a check
  "did not run", its name in `queue.checks` is wrong, or its workflow does not run on `queue/**` branches.
- **"Because it changed files that Git tracks":** the setup or the gate command changes a file that is in the repository, so the test was
  not one of the commit. Mostly it is a lock file: use `npm ci` in the place of `npm install`, for example.
- **"GitHub did not start the tests":** GitHub's own words follow. Mostly the account has used up its budget for GitHub Actions, which
  private repositories need. Settle that in the account's settings, then `lane mq resume`. `mode = "local"` needs no budget.
- **"Does not accept the tested commit":** the main branch refused the push three times in a row. On GitHub, a branch protection rule
  probably does not let the conductor's account push. Without a remote, the main checkout has changes in files that would be
  overwritten: commit or stash them.
- **"No check has started":** no workflow runs on `queue/**` branches, or a `paths` filter kept it from starting. See
  [the merge queue](merge-queue.md#mode--github-github-actions-tests-the-conductor-lands).
- **"Main moved 5 times meanwhile":** somebody pushes to the main branch more often than a test takes, and each time it begins again. Let
  those changes go through the queue too, or have them wait.
- **`.lanecrew/logs/conductor.log`** has every failure of the conductor.

## A pull request keeps coming back

The queue tests it together with the main branch as it is now, so it can fail there and be green on its own. In the lane's worktree,
merge the main branch and run `lane gate`: that is nearly what the queue tested. If the failure comes and goes, the test is flaky:
give it a lane of its own.

"Was added to it after it was queued": somebody pushed to the branch after `lane queue` or after the label was set. Look at that commit,
then queue the pull request again.

"Cancelled 3 times in a row": usually a test that hangs until the job's time limit. The log of the workflow run shows which one.

## A lane does not get past its tester

- **"A tester was asked to …", but it is gone:** the same command, such as `lane qa verify`, prints the text for a new one.
- **"Somebody else has changed them":** undo that change, or run `lane qa amend "<why>"`, and a tester looks at it. This also happens
  when a merge of the main branch had a conflict in one of its files.
- **"These tests pass although the work is not done":** either they test nothing, or there was code before there were tests. In that case
  the lane goes on without a tester: take `qa` out of `plan.toml`, and give the finished change to a reviewer.
- **The worker and the tester disagree:** the brief decides. When it can be read both ways, change its acceptance criteria, and tell the
  lane with `lane tell <lane> "<what changed>"`.

## The gate behaves differently in a worktree

`lane assess` shows it before a batch, and names the files that a worktree does not have.

A worktree holds only what Git knows. Files that Git ignores, such as `.env`, installed packages and build output, are missing. Let
`project.setup` create them, for example `setup = "npm ci && cp ../../../.env .env"`. The command runs in the lane's worktree, which is
`.lanecrew/worktrees/<lane>` unless you changed that.

If your tools find files in `.lanecrew/worktrees` that they should not see, put the worktrees outside of the repository:
`worktrees = "../my-project-lanes"`. Sessions then [need access to that folder](configuration.md#project).

## "Address already in use", or the wrong app

Two copies of the app want the same port. Give every lane [numbers of its own](web-apps.md). If you have done that:

- **The app does not read the variable.** It has to appear in its configuration, and nothing may overwrite it: look into `.env`.
- **Another program uses the port.** `lane show <lane>` says which of the lane's ports are in use. Mostly it is an app that the session
  has started without `lane serve`, and forgotten.

## The hooks do not work

`lane doctor` says whether they ran in this project. If not:

- Hooks are loaded when a session starts: open a new one after installing the plugin.
- They call `lane`, which must be on the `PATH` of Claude Code. An app that was started before you installed lanecrew may still have
  the old `PATH`: restart it.
- `.lanecrew/logs/hooks.log` has their errors.

## Start again from nothing

`lane close --force` archives the batch, whatever state it is in, and keeps every worktree that has work which has not landed. To throw
everything away, stop the conductor and the sessions, remove the worktrees (`git worktree list`, `git worktree remove <path>`), and
delete the `.lanecrew` folder.
