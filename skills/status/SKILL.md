---
description: Show the super-compact thread of this project (what is saved, a save in progress, a pending compaction).
disable-model-invocation: true
allowed-tools: Bash(python:*)
---
!`python "${CLAUDE_PLUGIN_ROOT}/super-compact.py" status --cwd "${CLAUDE_PROJECT_DIR}"`

Show the user the status above as is, in a code block. Do nothing else.
