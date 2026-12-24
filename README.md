# lanecrew

Run a batch of coding tasks in several Claude Code sessions at once, and land only what was tested together.

You plan a batch with one session, the **orchestrator**. Each task becomes a **lane** with its own brief, branch and worktree, and a
**worker** session takes it from the brief to a pull request. A small process, the **conductor**, hands out the lanes and runs a
**merge queue**, so that the main branch only ever moves to a commit that passed your tests. The conductor uses no tokens, and
neither does a session that waits.

It works with GitHub, or with nothing but Git on your own computer. It is plain Python without dependencies, for Linux, macOS and
Windows.

> **Status: 0.1, young.** It grew out of a private setup that ran real batches, and was rewritten so that others can use it. See
> [what has been tested](#what-has-been-tested).

## What it takes off your hands

| When several sessions work at once | lanecrew |
|---|---|
| Two changes are each green and break the main branch together. | Tests every change on top of what lands before it. |
| Two sessions edit the same files. | Each lane says which files it owns. Lanes that overlap run one after the other. |
| "All tests pass", but not on this commit. | Keeps a receipt for each tested commit, and accepts nothing else. |
| A skipped test makes a red build green. | Finds weakened checks. The pull request has to explain them. |
| The session that writes the code writes its tests too, with the same misunderstanding in both. | For the lanes you choose, [an independent tester](docs/how-it-works.md#an-independent-tester) sees the brief and not the plan. It writes tests first, and judges the result. |
| Three test suites at once bring the computer to its knees. | Heavy commands take turns. |
| Every copy of your web app wants port 3000, and the browser tests of one lane open the app of another. | Gives each lane [port numbers of its own](docs/web-apps.md). |
| Sessions poll, and burn tokens while they wait. | A wait is a background command. It wakes the session when there is something to do. |
| A session dies, or fills up in the middle of a task. | The next one takes over from the branch and the notes. The old one is locked out. |
| Questions get lost in five different chats. | They arrive in one place, with options and a recommendation. |

## See it run

```sh
uvx --from git+https://github.com/lanecrew-hq/lanecrew lane demo
```

This plays a small batch in a throwaway folder, with scripts in the place of Claude: no tokens, no account, about a minute. Two of its
lanes are fine on their own and break each other: one renames a function that the other calls. Git sees no conflict. Watch the queue
find it (shortened):

```text
queue: testing #1 #2 #3
queue: #1 #2 #3 dropped: red; half of it is tested next, to find the cause
queue: testing #1 #2
queue: #1 #2 dropped: red; half of it is tested next, to find the cause
queue: testing #1
BYE: done: landed as 92066fd0fa (pull request #1)
queue: testing #2 #3
queue: #2 #3 dropped: red; half of it is tested next, to find the cause
queue: testing #2
RENAME: resume: the queue sent pull request #2 back: the checks failed on main plus this pull request
RENAME: working: claimed by session demo-1
queue: testing #3
README: done: landed as aaa8ecea38 (pull request #3)
RENAME: queued: pull request #2
queue: testing #2
RENAME: done: landed as cd3d9e5845 (pull request #2)
```

## Install

You need [Claude Code](https://code.claude.com/docs/en/overview), Git 2.38 or newer, [uv](https://docs.astral.sh/uv/) and, for
repositories on GitHub, the [`gh` command](https://cli.github.com), logged in with `gh auth login`. uv
[brings a Python along](https://docs.astral.sh/uv/guides/install-python/#automatic-python-downloads) if yours is older than 3.11.

| Your system | Git, uv and `gh` | Good to know |
|---|---|---|
| Windows | `winget install Git.Git astral-sh.uv GitHub.cli` | Then restart the terminal and the Claude app, so that they find the new commands. |
| macOS | `brew install git uv gh` | The automated tests pass on a Mac. Nobody has run a whole batch there yet. |
| Linux | Git and [`gh`](https://github.com/cli/cli/blob/trunk/docs/install_linux.md) from packages, [uv](https://docs.astral.sh/uv/getting-started/installation/) with its installer | The Git of Ubuntu 22.04 is too old. [Here is a newer one](https://git-scm.com/install/linux). |

1. The `lane` command:

   ```sh
   uv tool install git+https://github.com/lanecrew-hq/lanecrew
   ```

   If your terminal does not find `lane` after that: `uv tool update-shell`, and open a new one. (`pipx install` with the same address
   works too, with Python 3.11 or newer.)

2. The Claude Code plugin, in your repository:

   ```sh
   claude plugin marketplace add lanecrew-hq/lanecrew
   claude plugin install lanecrew@lanecrew --scope project
   ```

3. Open Claude Code there, and type:

   ```text
   /lanecrew:setup
   ```

   The session writes the [settings](docs/configuration.md), tries your tests the way a lane would run them, and asks what only you can
   decide: what sessions may do without you, what must never happen, which files are risky. It changes no permissions and commits
   nothing before you agree. **To try lanecrew without risk, say so:** work then lands on a trial branch, and nothing is pushed.

By hand, it is `lane init`, `lane assess` and `lane doctor`. Each says what comes next.

To update both parts, between two batches: `uv tool upgrade lanecrew`, `claude plugin marketplace update lanecrew` and
`claude plugin update lanecrew@lanecrew`.

**We strongly recommend [Codex](https://learn.chatgpt.com/docs/codex/cli) as a second reviewer.** Claude writes the code and Claude reviews
it, and a model of another maker finds what both have missed. When Codex read lanecrew itself, it found almost 30 mistakes that 275 green
tests had not shown. You don't have to: `/lanecrew:setup` asks you, and
[here is what it takes](docs/how-it-works.md#a-second-reviewer-of-another-maker).

## Your first batch

Take two or three small tasks that you would like to have done anyway.

1. **Plan.** Open Claude Code in your repository and type:

   ```text
   /lanecrew:orchestrate Plan a batch: <your tasks>
   ```

   The session asks what it needs to know, and writes the plan and a brief for each lane. It starts the batch when you agree.

2. **Start the conductor** in a terminal, and leave it open:

   ```sh
   lane conductor
   ```

3. **Open a session for each lane** that can start, and type `/lanecrew:worker`. (Or let the conductor
   [start them](docs/configuration.md#starting-sessions-by-itself).)

4. **Go and do something else.** The orchestrator tells you when it needs a decision. `lane status` shows where everything stands:

   ```text
   Batch exports, running for 1 h 12 min: 1 of 4 lanes landed, 2 of 3 places taken, 0 sessions waiting for a lane.
   Goal: People can take their data with them

     CSV       done          20 min  pull request #41 landed as 5c1f0a9be2
     SETTINGS  working    1 h 9 min  last sign of life 2 min ago
     PDF       working       18 min  last sign of life 40 s ago
     HELP      waiting   1 h 12 min  after PDF
   ```

5. **Close.** When every lane has landed, the orchestrator measures whether the batch did what it was for, and writes a summary. If there
   is a remote, `git pull` then brings the work into your own checkout.

## Is it for you?

It pays off when you have several tasks that can be done side by side, tests that you trust, and a Claude plan that carries several
sessions at once. For one task at a time, use Claude Code as it is.

- **It is as good as your tests.** The queue lands whatever passes them.
- **Sessions run your code without you watching.** Read about [permissions](docs/configuration.md#permissions-in-claude-code) before
  you leave them alone.
- **Several sessions use up a plan several times as fast.** `cap` in the plan limits how many work at once, and `lane hold all` stops new
  ones.
- **One computer, one repository.** All sessions of a batch run on the same computer.

Is your project ready for it? Ask, before you install anything. In its folder:

```sh
uvx --from git+https://github.com/lanecrew-hq/lanecrew lane assess
```

This runs your setup and your tests in throwaway copies: alone, with broken code (do the tests notice?), and in two copies at the same
time. It says what to put right, and how long everything took. It gives no marks, and leaves your files as they are.

## Documentation

- [How it works](docs/how-it-works.md)
- [Configuration](docs/configuration.md): `lanecrew.toml`, the plan, briefs, notifications, permissions
- [Commands](docs/commands.md)
- [The merge queue](docs/merge-queue.md): GitHub, local, or by hand
- [Web apps](docs/web-apps.md): ports, browser tests, databases, and a warning before the main branch goes online
- [When something is stuck](docs/troubleshooting.md)
- [Design notes](docs/design-notes.md), for people who want to change it
- [Examples](examples): a plan and its briefs

The rules that sessions follow are in [`src/lanecrew/guides`](src/lanecrew/guides). `lane guide worker` prints them.

## What has been tested

- **Automated tests** with real Git repositories, on Windows, Linux and macOS, with Python 3.11 and 3.14.
- **The merge queue in a simulation:** 140 random histories in which people push, label and close at any moment, tests are cancelled, the
  network fails, and the conductor dies between any two steps. Only what was queued and tested has landed, and nothing was left behind.
  `tests/simulate.py` plays them, in local mode and against a GitHub in memory.
- **A whole batch by Claude agents** that knew only the guides, on a small practice project in local mode. One planned three lanes, two
  others worked on them at the same time, with a question and a checkpoint on the way. All three landed within eight minutes.
- **The independent tester by Claude agents**, on one more lane of that project. The first wrote 23 tests from the brief. All of them
  missed a mistake that had been put in on purpose. The second tester found it, and another one refused to weaken a test that was right.
- **A batch on the real GitHub**, in a small private repository: four lanes, worked on by two Claude agents, and two pull requests by hand.
  After 18 minutes all of it was on the main branch. One lane was sent back because another one had renamed what it used, and landed after
  its repair. Three things were done on purpose and did no harm: a commit that was pushed too late, a merge by hand in the middle of a
  test, and a conductor that was killed during another test. The tests ran on the author's computer, which reported them to GitHub as
  commit statuses.
- **A small web app** with Vite, an API in Node and browser tests with Playwright, on Windows in local mode: two lanes ran their apps and
  their tests at the same time, each on ports of its own, and both landed. Claude Code started the apps, and when it stopped one, nothing
  was left running.
- **`lane assess`** on the same app. Before it had port numbers, `lane assess` found that two copies wanted the same port. After that, it
  had nothing to say against it.
- **The plugin's hooks in Claude Code 2.1.289**, with scripted answers in the place of the model.

Not tried yet:

- **GitHub Actions from beginning to end.** On the real GitHub, the queue has seen only runs that failed. Begin with a repository where a
  mistake does no harm.
- **A batch on a Mac.**
- **Sessions that the conductor starts by itself.**

## Contributing and licence

[CONTRIBUTING.md](CONTRIBUTING.md) says how to run the tests. lanecrew is under the [MIT licence](LICENSE).
