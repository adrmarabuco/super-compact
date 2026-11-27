---
description: Replaces /compact. Saves the conversation to super-compact (final save, state block, last turns); then run /clear and the next session resumes from it.
disable-model-invocation: true
allowed-tools: Bash(python:*)
---
Run this command with the Bash tool in the foreground, with `timeout: 600000` and the description "super-compact: compacting before /clear":

```
python "${CLAUDE_PLUGIN_ROOT}/super-compact.py" compact --model "${user_config.model}" --session "${CLAUDE_SESSION_ID}" --cwd "${CLAUDE_PROJECT_DIR}"
```

When it finishes, tell the user in one or two lines how long it took and that they can now run /clear: the next session receives the resume package automatically. If the output says "degraded", say so and why. Do nothing else.
