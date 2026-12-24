# Changelog

## Not released yet

- `/lanecrew:setup`, or `lane guide setup`, sets up a project in one conversation: settings, permissions, tests on GitHub and rules. It
  offers a trial branch for the first batch.
- `lane assess` tries whether a project is ready for several lanes: setup and gate in new copies, with broken code, and in two copies at
  the same time. It works before `lane init`, and changes nothing.
- Every project has rules of its own, in `lanecrew-rules.md`. Workers, testers and the reviewer get them, and they stay from batch to
  batch. `lane init` writes the file with seven mistakes that happen in almost every app, and each batch adds what went wrong.
- The setup and the documentation strongly recommend Codex as a second reviewer. It is not required.
- `review_always` names the files where every change needs a review, however small, and a new one after each later change.
- `lane reviewed` needs `--commit`, the commit that was read: when the repairs after a review are large, somebody has to read them too.
- `lane pr` does not push a change to protected files before the orchestrator has approved it.
- For apps that listen on a port, every lane can have port numbers of its own: `[ports]` in `lanecrew.toml`. `lane init` sets this up when
  it finds a web app, and there is [a guide](docs/web-apps.md).
- `lane serve -- <command>` runs the app of a lane until its session lets go of the lane.
- When Claude Code stops a `lane gate`, a `lane run` or a `lane serve`, what it had started ends too.
- A session that loses its lane in the middle of a long command stops there, and leaves no receipt, push or label behind.
- `lane run` works in the lane's worktree, also when the session is in another folder.
- Lanes that own the same files or things never work at the same time, also when one of them comes back from the queue.
- The queue does not bring back commits that somebody took off the main branch, and does not take a merge into another branch for a
  landing. A skipped job no longer hides another one with the same name.
- The plugin's guard also refuses a merge or a push to the main branch behind `lane run --`.
- In local mode, a test of the queue that changes files which Git tracks counts as failed, as in `lane gate`.
- `lane init`, `lane start` and `lane doctor` say whether work is pushed, and where.
- `lane init` guesses the commands for .NET, Maven, Composer and Bun too. In a project with several build files, the one that says how
  to test goes first.
- `lane doctor` recommends naming the checks when several workflows run on the queue's branches.
- On a Mac, a port counts as free as soon as its server has ended.
- `lane mq` shows what is being tested first. Only GitHub's own words count as "GitHub did not start the tests", and not a similar
  sentence in a failed test.

## 0.1.0

The first version: lanes, briefs, the orchestrator's inbox, the gate and its receipts, independent testers, the merge queue for GitHub
and for local repositories, the conductor, the Claude Code plugin and `lane demo`.
