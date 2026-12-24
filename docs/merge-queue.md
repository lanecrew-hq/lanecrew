# The merge queue

Two pull requests can each be green and break the main branch together: one renames a function, the other calls it by its old
name. Git sees no conflict. With several sessions working at once this happens often, so nothing lands before it was tested
**together with everything that lands before it**.

## What it does

1. It takes up to `max_batch` queued pull requests, first come, first served, and merges them on top of the main branch into one
   commit. This happens in Git's object database; no worktree and no checkout of yours is touched.
2. It has that commit tested.
3. **Green:** the main branch moves forward to exactly that commit. What was tested is what lands.
4. **Red:** the batch is split, and the first half is tested alone, until one pull request has failed by itself. Then the main branch
   is tested without it. If that is green, the pull request goes back to its lane with a link to the failure, and the others land. If
   the main branch is broken itself, nobody is sent back: the queue pauses and tells the orchestrator.
5. **The main branch moved meanwhile:** the batch is built and tested again on top of it.

**What was queued is what lands.** When a commit is added to a queued pull request, the queue sends it back, because nobody has tested
or read that version. Queue it again when it is ready.

A pull request that conflicts with the main branch goes back at once, with the names of the files. One that conflicts with a
pull request ahead of it waits until that one has landed.

Checks that were cancelled say nothing about a change, so that batch is simply tested again. But a test that hangs until its time limit
looks the same. So when it happens again and again, it counts as failed.

## Three ways to use it

### `mode = "github"`: GitHub Actions tests, the conductor lands

Each batch is pushed to a branch `queue/<time>-<commit>`. A workflow must run on those branches:

```yaml
name: tests
on:
  pull_request:
  push:
    branches: ["queue/**"]
concurrency:
  # Only one batch is tested at a time, so a newer queue run makes the older one useless.
  group: ${{ github.workflow }}-${{ startsWith(github.ref, 'refs/heads/queue/') && 'queue' || github.ref }}
  cancel-in-progress: true
jobs:
  test:
    runs-on: ubuntu-latest
    timeout-minutes: 30
    steps:
      - uses: actions/checkout@v7
      - run: ./test.sh
```

- You need the [`gh` command](https://cli.github.com), logged in with an account that may push to the main branch.
- **Which checks count.** With `checks = []`, every workflow run on the commit must succeed. The queue cannot know then that one of them
  should have started and did not, so it is safer to name them: `checks = ["test"]`. A named check counts as failed when it was only
  skipped, or is still not there ten minutes after everything else is done.
  - The name of a check is [the name of the job](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/troubleshooting-rules),
    without the workflow in front of it.
  - Another CI system works as well. It tests the `queue/**` branches and reports a check or a commit status, with the name that you
    put into `checks`.
  - Give each job a name of its own. When two jobs have the same name, both have to be green.
  - Log `gh` in through the browser (`gh auth login`), not with a fine-grained token: those
    [cannot read checks](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens)
    yet.
- **No `paths` filter for queue branches.** Nothing lands while no workflow starts, and a batch that only touches files outside of the
  filter starts none. The same goes for `[skip ci]` in the message of a commit; the queue takes such marks out of its own messages.
- **Give every job a `timeout-minutes`.** Nothing else lands while a test hangs, and without it GitHub
  [waits for six hours](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#jobsjob_idtimeout-minutes).
- **When GitHub does not start the tests at all,** for example because a private repository has used up the account's budget for
  Actions, the queue pauses and shows GitHub's words. No pull request is sent back for it.
- **A protected main branch** must let the conductor's account push. The queue makes merge commits and does not sign them, so rules that
  ask for [signed commits or a linear history](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches)
  do not fit it. When the push was refused three times in a row, the queue pauses and shows GitHub's words.
- **Whoever may set a label can land code** that is on a branch of your repository. On GitHub that includes people with
  [the Triage role](https://docs.github.com/en/organizations/managing-user-access-to-your-organizations-repositories/managing-repository-roles/repository-roles-for-an-organization),
  who cannot push by themselves.
- GitHub marks the pull requests as merged by itself, because
  [their commits are on the main branch](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/incorporating-changes-from-a-pull-request/about-pull-request-merges).
- **Cost:** one CI run for each batch, and a few more when one is red: to find the pull request at fault, and one of the main branch by
  itself. The commit that lands was tested already, so the workflow does not have to run again on pushes to the main branch.

### `mode = "local"`: this computer tests

The gate command tests each batch in a worktree of its own (`.lanecrew/worktrees/.queue`), and the main branch moves forward
locally, or on the remote if there is one. (With `remote = ""` nothing is pushed, also when there is one.) Pull requests are entries in
lanecrew's own list. No GitHub, no CI, no account.

The queue always tests by itself, also when the gate has passed in the lane's worktree: a file that Git ignores may have helped there. Its
own worktree is cleaned before each test, except for ignored files, so that installed packages and build output can be used again. If you
suspect those, delete the folder; the next test makes a new one.

A test that changes files which Git tracks counts as failed, as it does in `lane gate`, because it did not test the commit. Mostly the
setup command does that, when it installs packages and rewrites their lock file. Use one that only reads that file, such as `npm ci`.

If you have the main branch checked out in the main checkout, and there is no remote, your files move forward with each landing.
Git refuses that when you have changed one of the same files; the queue then pauses until you have put your changes away.

### `mode = "manual"`: people merge

lanecrew opens pull requests, labels them when they are ready, and follows them. A lane is done when its pull request was merged,
in whichever way. It goes back to work when the checks turn red, or when an owner, a member or a collaborator of the repository asks for
changes in a review. Use this mode when people must approve every change, or with [GitHub's own merge queue](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue),
which exists for public repositories of organizations and for GitHub Enterprise Cloud.

## By hand

- `lane mq` shows the queue, `lane mq pause` stops it, `lane mq resume` goes on.
- `lane mq first <number>` tests a queued pull request next, and by itself. Use it for the one that repairs a broken main branch.
- Any pull request can use the queue, also one without a lane. `lane mq add <number>` queues it as it is now and prints its last commit.
  With `--commit <commit>` it does so only if that is the last one: give the commit that you have read.
- The label alone works too. Then the commit counts that the conductor finds when it looks next: within half a minute if it is running,
  later if it is not.
- For a pull request from a fork the label is not enough, because its author can add a commit in that time: use `lane mq add`. The queue
  runs your workflow on it with the rights of a branch in your repository, so read it first. A commit that is pushed after you have
  queued it does not run: the queue sends the pull request back.
- Take the label off, or close the pull request, and the lane is paused until the orchestrator says how it goes on.
- Merge a pull request into the main branch yourself, and its lane is done. If a session was still working on it, that session is told.
  A lane whose pull request goes into another branch waits until the orchestrator says how it goes on.
- You can push to the main branch at any time. The queue notices and tests again on top of it. When that happens more often than a test
  takes, nothing lands; the queue says so after an hour.
- You can also take commits off the main branch, by a forced push. The queue then refuses pull requests that would bring them back, and
  says how to repair the branch.

The labels `queue-testing` and `queue-bounced` show where a pull request is. They are only for people; the queue does not rely on
them.
