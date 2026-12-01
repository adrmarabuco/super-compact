---
name: super-compact-resume
description: Choose a saved super-compact thread and resume it in Codex. Use when the user asks to resume with super-compact.
---

Find `super-compact.py` at the plugin root, two directories above this skill's directory. Use the user's project as the command's working directory.

1. Run `python "<plugin-root>/super-compact.py" threads --project-only --format picker`.
2. Ask which thread to resume. Show each numbered title, activity time and request excerpt. Resolve a number using the full ID from this displayed list. Put the thread marked `[active]` first and select it by default when the interface supports preselection. In plain chat, label it **Default** and let the user confirm it by replying "yes". When there is no active thread, ask for an explicit choice. If there are no threads, report that there is nothing to resume.
3. Wait for confirmation even if only one thread exists. Then run `python "<plugin-root>/super-compact.py" resume --agent codex --thread "<chosen-id>" --format file`. If the CLI needs a session ID, use the UUID of the current Codex conversation.
4. Read the indicated file before acting on the package. Report where the work stands and wait for the user's instruction.
