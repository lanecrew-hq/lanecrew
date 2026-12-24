# Setting up lanecrew for a project

No permission changes and nothing is committed before the person's yes.

## Before the first batch

1. **Look first.** Run `lane init` if there is no `lanecrew.toml`, then `lane doctor`, and `lane assess` in the background. What
   was repaired here again and again? `git log` shows it.
2. **Ask everything at once,** except what the project has told you, each with your own guess, so that a "yes" is enough:
   - What may sessions do without asking you? Nobody watches them, and one that asks stands still until somebody answers.
   - Where does finished work land: on your main branch, or on a trial branch first?
   - What must never happen here? In which files does a small mistake cost the most? What needs your OK?
   - What has gone wrong more than once, and what do the tests not see?
   - May Codex review too? Advise it strongly: it is a model of another maker, and finds what Claude overlooks. It needs the `codex`
     command and an account with OpenAI, who then get to see the code.
   - Should sessions open by themselves, and urgent questions come to your phone?
3. **Put each answer where it works best.** A check that runs by itself is better than a rule that somebody has to remember.

   | An answer about | Goes into |
   |---|---|
   | what sessions may do | the project's permissions in your agent program. A worker needs `lane`, `git` and editing. Tell the person what that means: `lane run` and `lane gate` run any code |
   | a trial | `main = "trial"` and `remote = ""` under `[project]`, `mode = "local"` under `[queue]` |
   | Codex | `lanecrew-rules.md`: "Codex reviews every change that needs a review." Allow `codex exec` in the permissions, and try it once |
   | files where a small mistake is expensive | `review_always` under `[pull_request]`: somebody else reviews every change |
   | files that change only with the person's OK | `protected` under `[gate]`: the lane stops until the orchestrator has asked them. Your list replaces the default, so begin it with `".github/workflows/**", "lanecrew.toml", "lanecrew-rules.md"` |
   | sessions that open by themselves, messages | `[launch]` and `[notify]` |
   | what a command can check | the tests, a linter or the gate command; a lane, if that is more than a small change |
   | everything else | `lanecrew-rules.md` |

   All settings, with examples: https://raw.githubusercontent.com/lanecrew-hq/lanecrew/main/docs/configuration.md
4. **Show the person all of it,** with what `lane doctor` and `lane assess` want repaired. What you found broken on the way is no
   rule, but a good first lane. After their yes, commit it on the main branch, and push it if there is a remote. For a trial, run
   `git switch -c trial` before you commit, and push nothing: the main branch then stays as it is. You are done when `lane assess` and
   `lane doctor` find nothing more to put right.

## Rules

Every worker, reviewer and tester reads `lanecrew-rules.md` in every batch, so keep it short: twenty points at most. A good one
is about this project, gives its reason, and can be checked: "Amounts are whole cents, because rounding has cost us money." Keep
the mistakes that `lane init` has put there, unless one makes no sense here, and don't repeat `CLAUDE.md`. What holds for one
batch only goes into `.lanecrew/briefs/COMMON.md`.

## After each batch

1. What went wrong, and can it happen again? See the summary, `lane log` and the pull requests: lanes that came back, what
   reviewers and testers found, questions that came twice.
2. Suggest at most three changes, each with what happened: a test or a setting if one can catch it, or else a rule. Suggest also
   to drop a rule that has caught nothing for several batches.
3. Write and commit what the person agrees to.
