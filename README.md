# Super Compact

A replacement for `/compact` in Claude Code and Codex. It records the conversation as a graph of small notes while you work. Before `/clear` it saves a state block, the graph index and the last turns. After `/clear` the new session receives a resume package and continues from there. Claude Code and Codex share one thread, so you can compact in one agent and resume in the other.

**At a glance**
- **Nothing is re-summarised**: each stretch of the conversation is recorded once, and later saves only add to it.
- **Small index, detail on demand**: the index is always loaded; the agent opens a note only when it needs it.
- **Saves run in the background** after each turn, so `/super-compact:compact` only has the last stretch left to save.
- **A cheap model writes the graph**, through the CLI and quota of the agent that triggered the save, never the main agent.
- **Visible state**: a status bar tells you what is saved, what is not, who writes, and when it is safe to `/clear`.
- **Private**: everything stays in `~/.super-compact` on your machine, outside any repository.

## What it shows

The status bar (Claude Code) sits under the plugin's name:

```
claude-haiku-5-5 · −9k tokens · 8 messages · ▮▮▮▯▯ 60% to next save
```

- **Writer model**: the model that will write the next save.
- **Tokens**: content not yet saved to the graph. It is not your context window use.
- **Messages**: unsaved messages.
- **Next-save meter**: how close the unsaved text is to the automatic save (`auto-save off` when it is disabled).

States:
- `writing · step 2/3 · ~40 s left`: a save is running.
- `up to date`: nothing unsaved.
- `ready for /clear`: `compact` finished and the package is waiting. `⚠ package saved with limits` means the save could not finish and the package carries more raw turns instead.
- `resumed · 17 nodes`: this session was started from a package.

Warnings:
- `▲ compact soon (87%)`: context window use is at or above the `compact_warn` threshold.
- `⚠ last save failed (reason)`: the last save did not finish. Nothing is lost; the next save picks it up.
- `⚠ <active model> … <configured model> unavailable`: the configured writer was refused and the active model wrote instead.

`/super-compact-config` opens a settings pane beside the chat.

## Usage

**Claude Code**

```
/super-compact:compact   # save the conversation and prepare the resume package; then run /clear
/clear                   # the new session receives the resume package
/super-compact:save      # save the conversation now
/super-compact:resume    # choose a thread and load its package by hand
/super-compact:status    # active thread, running save, pending compaction
/super-compact-config    # settings pane
```

With `auto_save` on, a background save runs after each turn once enough unsaved text has built up. You run `/clear` yourself.

**Codex**

```
$super-compact-compact   # save and prepare the resume package
$super-compact-resume    # choose a thread and load its package
```

**Across agents**: compact in one agent, then resume in the other. `resume` lists the project's threads, by title, last activity and latest user request. Reply with the displayed number to confirm. The active thread comes first. After a save, resume uses the latest recorded turns and graph changes. An older compaction summary appears as historical context.

**CLI**

```
python super-compact.py compact|save|resume|status|config|threads
```

Add `--agent codex` for a Codex conversation.

## Settings

| Setting | Default | What it does | Values |
| --- | --- | --- | --- |
| `auto_save` | on | Save in the background after each turn | `on`, `off` |
| `auto_save_chars` | 60000 | Unsaved characters that trigger an automatic save | 5k to 500k (`60000`, `60k`, `7.5k`) |
| `compact_warn` | 85 | Context window use that shows `compact soon` | 50 to 99 (percent), `off` |
| `claude_model` | `claude-haiku-5-5` | Writer model for Claude Code | any id `claude -p` accepts |
| `codex_model` | `gpt-6-luna` | Writer model for Codex | any id `codex exec` accepts |
| `status_line` | all six | Items in the status bar, in order | `model`, `unsaved-tokens`, `unsaved-messages`, `next-save`, `step`, `eta`; may be empty |

Change them in the settings pane (`/super-compact-config`) or with the CLI: `python super-compact.py config` shows them, `config <key> <value>` sets one and `config --reset <key>` restores the default. They are stored in `~/.super-compact/config.json`.

In Claude Code, `auto_save`, `model` and `status_line` are also plugin options. A plugin option you set overrides `config.json`.

## Who writes the graph

A cheap model of the agent that triggers the save, through that agent's own CLI and quota: `claude -p` with `claude_model` for Claude Code, `codex exec` with `codex_model` for Codex. The main agent never writes it. If the configured model is refused, the active model writes instead, and the status bar and the command output say so. Every save names its writer.

## Install

Requires Python 3 (standard library only), and the `claude` CLI for Claude Code or the `codex` CLI for Codex.

**Claude Code**

```
/plugin marketplace add adrmarabuco/super-compact
/plugin install super-compact@super-compact
```

Then run `/reload-plugins`, or start a new session.

**Codex**

```
codex plugin marketplace add adrmarabuco/super-compact
codex plugin add super-compact@super-compact
```

Then start a new Codex session and invoke `$super-compact-compact` or `$super-compact-resume`.

## How it works

While you work, Super Compact reads the conversation's transcript and a cheap writer model turns the new turns into notes: goals, decisions with their reasons and rejected options, tasks, dead ends and open questions. Each note is written once and never edited; a changed decision becomes a new note that supersedes the old one.

When you compact, it writes a state block (current task, next step, your last request, what is done but not yet validated, constraints you set) and keeps the last turns. After `/clear`, the new session receives the state block, the index of notes and the last turns, and opens individual notes only when it needs them.

The notes are kept per thread, not per session, so one thread can span several `/clear`s and both agents.

## License

Not yet licensed.
