---
name: super-compact-compact
description: Save the current Codex conversation and prepare a super-compact resume package. Use when the user asks to compact with super-compact.
---

Find `super-compact.py` at the plugin root, two directories above this skill's directory. Use the user's project as the working directory.

Run `python "<plugin-root>/super-compact.py" compact --agent codex` after the user authorizes the configured builder if it consumes quota. If the CLI needs a session ID, pass `--session` with the UUID of the current Codex conversation.

Wait for the command to finish. Report the thread ID and whether the package is ready. If the run was degraded, report the reason. To load the package in a new Codex conversation, invoke `$super-compact-resume`.
