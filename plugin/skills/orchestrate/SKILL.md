---
name: orchestrate
description: Plan and run a lanecrew batch, that is, several coding tasks in parallel Claude Code sessions that land through a merge queue. Use when the user asks to orchestrate, plan or run a batch of tasks in parallel lanes in a repository that has a lanecrew.toml, or to take over a batch that is running.
---

Run `lane guide orchestrator` and follow it. It is the whole procedure, from the plan to the summary.

- If `lane` is not found, lanecrew is not installed on this computer. Say so, and point to the installation section of its
  README. Don't work around it.
- If there is no `lanecrew.toml` in the repository, offer to set lanecrew up first: `lane guide setup`.
- If `lane status` shows a running batch, you are taking over: run `lane orchestrate`, then `lane inbox`.

$ARGUMENTS
