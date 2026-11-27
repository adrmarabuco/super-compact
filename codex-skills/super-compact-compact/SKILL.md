---
name: super-compact-compact
description: Save the current Codex conversation and prepare a super-compact resume package. Use when the user asks to compact with super-compact.
---

Find `super-compact.py` at the plugin root, two directories above this skill's directory. Use the user's project as the working directory.

Run `python "<plugin-root>/super-compact.py" compact --agent codex`. If the CLI needs a session ID, pass `--session` with the UUID of the current Codex conversation. Do not write the summary yourself: the CLI hands it to a cheap Codex model through `codex exec` (the `codex_model` setting, `gpt-6-luna` to start), and its first output line names that writer.

Wait for the command to finish. Report the thread ID, the model that wrote the package (as the output names it), and whether the package is ready. If the output says the configured model was not available and the active model wrote instead, say that first. If the run was degraded, report the reason. To load the package in a new Codex conversation, invoke `$super-compact-resume`.
