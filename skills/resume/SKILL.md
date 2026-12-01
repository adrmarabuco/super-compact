---
description: Load the resume package left by /super-compact:compact and continue the work from it (manual alternative to the automatic injection after /clear).
disable-model-invocation: true
allowed-tools: Bash(python:*)
---
!`python "${CLAUDE_PLUGIN_ROOT}/super-compact.py" threads --project-only --format picker --cwd "${CLAUDE_PROJECT_DIR}"`

Show the project threads and ask which one to resume. Show each numbered title, activity time and request excerpt. Resolve a number using the full ID from this displayed list. Put the thread marked `[active]` first and select it by default when the interface supports preselection. In plain chat, label it **Default** and let the user confirm it by replying "yes". If there is no active thread, ask for an explicit choice. If there are no threads, report that there is nothing to resume.

Wait for confirmation even if there is only one thread. Once the user confirms, use the Bash tool to run the following command with their chosen thread ID:

```
python "${CLAUDE_PLUGIN_ROOT}/super-compact.py" resume --thread "<thread-id>" --format file --session "${CLAUDE_SESSION_ID}" --cwd "${CLAUDE_PROJECT_DIR}"
```

Read the indicated file before acting on the package. Report where the work stands and wait for the user's instruction.
