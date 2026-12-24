# Configuration

lanecrew reads two files, both in the main checkout: `lanecrew.toml` for the project, which you commit, and
`.lanecrew/plan.toml` for one batch, which Git ignores. A mistake in either is an error with a hint, never ignored. What the
sessions should know about your project goes into a third one, in your own words: `lanecrew-rules.md`.

A lane works on a branch, and could change `lanecrew.toml` or the rules there. That has no effect until it lands: both are always
read from the main checkout.

- [Settings: `lanecrew.toml`](#settings-lanecrewtoml)
- [Rules: `lanecrew-rules.md`](#rules-lanecrew-rulesmd)
- [The plan: `plan.toml`](#the-plan-plantoml)
- [Briefs](#briefs)
- [Starting sessions by itself](#starting-sessions-by-itself)
- [Notifications](#notifications)
- [The conductor without a terminal](#the-conductor-without-a-terminal)
- [Permissions in Claude Code](#permissions-in-claude-code)
- [Environment variables](#environment-variables)

## Settings: `lanecrew.toml`

`lane init` writes this file with a guess for your project. Only what differs from the defaults has to be in it.

### `[project]`

| Setting | Default | Meaning |
|---|---|---|
| `main` | `"main"` | The branch that work lands on. |
| `remote` | `"origin"` | The remote it is pushed to. With `""`, or a name that no remote has, nothing is pushed and everything stays on this computer. That needs `queue.mode = "local"`. |
| `branch_prefix` | `"lane/"` | A lane's branch is this and its id: `lane/CSV`. |
| `state` | `".lanecrew"` | The folder for the plan, the briefs, the state and the logs. It ignores itself in Git. |
| `worktrees` | `""` | Where the lanes' worktrees go, for example `"../shop-lanes"`. Empty: a folder inside the state folder. A folder outside of the project must also be in `permissions.additionalDirectories` of Claude Code. |
| `setup` | `""` | A command that prepares a new worktree, for example `"npm ci"`. |

### `[gate]`

The gate is the command that says whether your project works. It must fail when anything is wrong.

| Setting | Default | Meaning |
|---|---|---|
| `command` | `""` | The command. A string runs in the shell (`/bin/sh`, or `cmd.exe` on Windows), a list of words without one. |
| `timeout_minutes` | `60` | After this long, the gate and everything it started are ended, and it counts as failed. |
| `parallel` | `1` | How many gates, `lane run` commands and local queue checks may run at the same time on this computer. |
| `protected` | `[".github/workflows/**", "lanecrew.toml", "lanecrew-rules.md"]` | Files that decide what is checked. A lane that changes one needs `lane approve` before its work is pushed. |

### `[pull_request]`

| Setting | Default | Meaning |
|---|---|---|
| `required_lines` | `["Evidence:", "Noticed:"]` | What every description must say something about. `[]` for nothing. |
| `review_above_lines` | `400` | A lane that changes more lines than this needs a review by someone who did not write it. `0` for never. |
| `review_ignore` | `["*.md", "*.lock", "*-lock.json", "*-lock.yaml"]` | Files that do not count towards that. |
| `review_always` | `[]` | Files where a small mistake is expensive, for example `["src/auth/**", "migrations/**"]`. Every change to them needs such a review, whatever its size. Any later change to them needs a new review; in other files, more than 30 changed lines do. To have the orchestrator approve the changes too, add the files to `gate.protected`. |

### `[queue]`

| Setting | Default | Meaning |
|---|---|---|
| `mode` | `"github"` | `"github"`, `"local"` or `"manual"`: see [the merge queue](merge-queue.md). Change it between two batches: `"local"` has its own list of pull requests. |
| `checks` | `[]` | GitHub: [the names of the checks](merge-queue.md#mode--github-github-actions-tests-the-conductor-lands) that must be green. Empty: every workflow that runs on the commit. |
| `max_batch` | `3` | How many pull requests are tested and landed together. `1` for one at a time. |
| `label` | `"queue"` | The label that puts a pull request into the queue. |
| `slow_after_minutes` | `60` | When the queue has had no result for this long, the orchestrator is told. |

### `[conductor]`

| Setting | Default | Meaning |
|---|---|---|
| `interval_seconds` | `30` | The pause between two passes. |
| `stale_minutes` | `45` | A session that shows no sign of life for this long is reported. |
| `unclaimed_minutes` | `10` | A lane that was offered to a session and not taken goes to the next one after this long. |
| `fixup_slots` | `1` | How many lanes that came back from the queue may work above the plan's `cap`. |
| `group_seconds` | `45` | Events that are not urgent wait this long for others, so that the orchestrator wakes once for all of them. |

### `[ports]`

For apps that listen on a port: every lane gets numbers of its own, so that several copies can run at the same time. How to use them:
[web apps](web-apps.md).

| Setting | Default | Meaning |
|---|---|---|
| `names` | `[]` | The environment variables that get a number, for example `["PORT", "TEST_PORT"]`. At most ten. Empty: none. |
| `first` | `20000` | Where the numbers begin. Every lane has ten in a row. A second project on the same computer should begin somewhere else. |

### `[launch]` and `[notify]`

| Setting | Default | Meaning |
|---|---|---|
| `launch.command` | `[]` | A command, as a list of words, that [starts a session](#starting-sessions-by-itself) for a lane that has none. |
| `notify.command` | `[]` | A command, as a list of words, that [tells you](#notifications) about urgent events. |

### To try it without risk

Let the work land on a branch of its own, and push nothing. Your main branch and your remote then stay as they are. Run
`git switch -c trial`, and commit this there:

```toml
[project]
main = "trial"
remote = ""

[queue]
mode = "local"
```

`git switch main` leads back. To keep the work, put your own values into these three settings, commit, and merge `trial` into your main
branch.

## Rules: `lanecrew-rules.md`

What a setting cannot say stands here: what must never happen, how you work, which mistakes to look for. Every worker and tester gets
the file, and the plugin's reviewer checks each change against it. You commit it, and it stays from batch to batch.

`lane init` writes it with seven mistakes that happen in almost every app, and `/lanecrew:setup` fits it to your project. (Without the
plugin, tell your session to follow `lane guide setup`.) After each batch, the orchestrator suggests at most three changes, from what
went wrong. You decide.

## The plan: `plan.toml`

```toml
name = "exports"
goal = "People can take their data with them"
measure = "the five export requests from support work without help"
cap = 3

[[lane]]
id = "CSV"
title = "Export a list as CSV"
model = "sonnet"
owns = ["src/export/**"]
qa = true

[[lane]]
id = "PDF"
title = "Export a report as PDF"
deps = ["CSV"]
owns = ["src/report/**"]
checkpoint = "export-format"
```

| Key | Meaning |
|---|---|
| `name` | A short word for the batch. The archive is named after it. |
| `goal`, `measure` | What should be better at the end, and how you will tell. `lane close` asks for the result of `measure`. |
| `cap` | How many lanes work at the same time. Default 3. `lane cap` changes it while the batch runs. |

Each `[[lane]]`, in order of priority:

| Key | Meaning |
|---|---|
| `id` | Letters, digits, dashes, underscores and single dots. It names the branch and the worktree. The only key that is required. |
| `title` | What the lane does, in a few words. |
| `model` | Only a session that said `lane work --model <this>` gets the lane, or one that named no model. Families match: `sonnet` fits every Sonnet. |
| `effort` | The same for the effort level. |
| `deps` | Lanes that must have landed first. |
| `owns` | Paths or globs this lane changes. Two lanes with overlapping entries never work at the same time. Things that are not files work too, with a prefix: `db:migrations`. |
| `checkpoint` | The lane starts only after `lane pass <this name> "<what was checked>"`. |
| `qa` | `true` gives the lane [an independent tester](how-it-works.md#an-independent-tester). |

Globs are compared by the folder in front of the first `*`, so `src/*.py` and `src/web/**` count as overlapping. It errs on
the safe side.

You can edit the plan while the batch runs. New lanes join, and lanes that never started leave when their entry is removed.

## Briefs

`.lanecrew/briefs/<lane>.md` says what to do. It needs a heading that contains the words "Acceptance criteria" with a list
below it. Every entry up to the next heading of the same level is a criterion. Without them the lane does not start, and the
orchestrator is told. `.lanecrew/briefs/COMMON.md`, if there is one, is shown to every lane of the batch, and archived with it.
[An example](../examples/briefs/CSV.md).

## Starting sessions by itself

Without `[launch]`, `lane status` and an event say which lanes need a session, and you open them. With it, the conductor does.
The command is yours; these words in it are replaced:

| Word | Becomes |
|---|---|
| `{prompt}` | The text that turns a session into a worker for this lane. |
| `{lane}` | The lane's id. |
| `{model}`, `{effort}` | What the plan asks for. When it asks for nothing, the option in front of it is left out as well. |

For Claude Code's [background sessions](https://code.claude.com/docs/en/agent-view), which you can watch and join with
`claude agents`:

```toml
[launch]
command = ["claude", "--bg", "{prompt}", "--name", "{lane}", "--model", "{model}"]
```

Take a kind of session that stays open, like this one. `claude -p` does not fit: it ends after its first wait, and the lane then
stands still.

First, run `claude` in the project once and accept the question whether you trust the folder. Until then
[a script cannot start background sessions there](https://code.claude.com/docs/en/permissions). Read about
[permissions](#permissions-in-claude-code) too: nobody sits in front of these sessions.

The conductor starts at most three sessions for a lane, ten minutes apart, and stops when one shows up. What the command prints
goes to `.lanecrew/logs/launch.log`. Claude Code may end a background session that has been idle for an hour. That does no harm: a
lane that comes back from the queue later gets a new session, which reads the branch, the brief and the notes.

## Notifications

Urgent events (a question, a silent session, a paused queue, the end of the batch) go to `notify.command` once each, with
`{text}` replaced. Anything that takes a text works:

```toml
[notify]
command = ["ntfy", "publish", "my-secret-topic", "{text}"]     # a push message, with ntfy.sh
# command = ["notify-send", "lanecrew", "{text}"]              # Linux desktop
```

The text can hold names of lanes and files, and the words of a question. Send it only where those may go.

## The conductor without a terminal

`lane conductor` runs until you stop it. `lane conductor --once` makes a single pass, for a scheduler that runs it every minute:

```sh
# cron
* * * * * cd /home/me/shop && /home/me/.local/bin/lane conductor --once >> .lanecrew/logs/cron.log 2>&1
```

```bat
:: Windows Task Scheduler
schtasks /Create /TN "lanecrew shop" /SC MINUTE /TR "cmd /c cd /d C:\code\shop && lane conductor --once"
```

A scheduler often has a shorter `PATH` than your terminal. `git`, `gh` and the gate command must be found there too.

## Permissions in Claude Code

A worker that stops at a permission prompt stands still until you answer it, in that session. (With the plugin you are told, as an
urgent event.) So decide beforehand what sessions may do in this project, in `.claude/settings.json`:

```json
{
  "permissions": {
    "allow": ["Bash(lane *)", "Bash(git *)", "Edit"]
  }
}
```

Claude Code [ignores these `allow` rules](https://code.claude.com/docs/en/permissions) until you have trusted the folder, by running
`claude` in it once.

Know what that means. `lane run` and `lane serve` run any command, and `lane gate` runs the code that the lane has just written. A
session with these rules can therefore do whatever your account can. That is true of every agent that may edit code and run its
tests, but here nobody watches. For real separation, run the batch in a container, in a virtual machine or under an account of its
own.

- To be asked before each of those commands, add `"ask": ["Bash(lane run *)", "Bash(lane serve *)"]`.
  [An `ask` rule wins over an `allow` rule](https://code.claude.com/docs/en/permissions).
- [Auto mode](https://code.claude.com/docs/en/permission-modes) has a second model check each action, and works with lanecrew.
- On Windows, sessions may use the PowerShell tool instead of Bash. Write the same rules for it: `PowerShell(lane *)` and so on.

The plugin's guard and the Git hook stop a session from pushing to the main branch or merging past the queue. They catch mistakes.
They do not hold back a program that means to get around them; a protected branch on GitHub does.

## Environment variables

| Variable | Meaning |
|---|---|
| `LANECREW_SESSION` | The id of the session, in place of Claude Code's own `CLAUDE_CODE_SESSION_ID`. For other agents, and for tests. |
| `LANECREW_ROOT` | The main checkout, when it cannot be found from the current folder. |
| `LANECREW_LANDING` | Set to `1` while the queue pushes, for a pre-push hook of yours that should then not run tests again. |
| `LANECREW_LANE` | The lane's id, in every command that `lane` runs for it: setup, gate, `lane run`, `lane serve`, its tester's tests. They also have the numbers of [`[ports]`](#ports). |
