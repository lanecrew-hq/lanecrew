---
name: worker
description: Turn this session into a lanecrew worker, which waits for a lane, does the task in a worktree of its own and hands it to the merge queue. Use when the user asks this session to work as a worker, take a lane or join the batch in a repository that has a lanecrew.toml.
---

Run `lane guide worker` and follow it.

If `lane` is not found, lanecrew is not installed on this computer. Say so, and point to the installation section of its
README. Don't work around it.

If a lane is named here, wait for that one with `lane work --lane <lane>`: $ARGUMENTS
