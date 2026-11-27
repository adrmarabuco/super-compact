---
description: Record the conversation so far in the super-compact graph now (with the auto_save setting on, this also happens in background after each turn).
disable-model-invocation: true
allowed-tools: Bash(python:*)
---
Run this command with the Bash tool, with `run_in_background: true` and the description "super-compact: saving the conversation":

```
python "${CLAUDE_PLUGIN_ROOT}/super-compact.py" save --force --model '${user_config.model}' --session "${CLAUDE_SESSION_ID}" --cwd "${CLAUDE_PROJECT_DIR}"
```

Then tell the user in one line that the save is running as a background task, quoting the model that writes and the time estimate from its first output line if it is already there, and that you will report when it finishes. When the task finishes, report its last line in one sentence. Do nothing else.
