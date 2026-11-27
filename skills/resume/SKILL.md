---
description: Load the resume package left by /super-compact:compact and continue the work from it (manual alternative to the automatic injection after /clear).
disable-model-invocation: true
allowed-tools: Bash(python:*)
---
!`python "${CLAUDE_PLUGIN_ROOT}/super-compact.py" resume --max-chars 20000 --session "${CLAUDE_SESSION_ID}" --cwd "${CLAUDE_PROJECT_DIR}"`

The text above is your resume package. Follow it: if it tells you to read a file first, read it now. Then tell the user in two or three lines where the work stands and what the next step is, and wait for their instruction.
