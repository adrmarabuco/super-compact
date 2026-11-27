"""Builder: an external LLM command that turns (current graph + new segment) into a delta.

The command reads the prompt on stdin and writes the answer on stdout. If stdout is a JSON object
with "result" (as `claude -p --output-format json` prints), that field is the answer; otherwise the
whole stdout is. Raw output is saved before parsing; invalid JSON gets one repair call.

The builder runs with SUPER_COMPACT_BUILDER_RUNNING=1 so the agent hooks it may trigger can no-op.
"""
import json, os, re, shlex, subprocess, time

from . import store

SYSTEM = "You are a careful technical note-taker. Follow the output format exactly."


class BuilderError(Exception):
    pass


def command(cfg):
    env = os.environ.get("SUPER_COMPACT_BUILDER")
    cmd = env if env is not None else cfg.get("builder")
    if cmd:
        if isinstance(cmd, list):
            return cmd
        cmd = cmd.strip()
        return json.loads(cmd) if cmd.startswith("[") else shlex.split(cmd, posix=os.name != "nt")
    model = os.environ.get("SUPER_COMPACT_MODEL") or cfg["model"]
    return ["claude", "-p", "--model", model, "--tools", "", "--strict-mcp-config",
            "--disable-slash-commands", "--setting-sources", "", "--system-prompt", SYSTEM,
            "--output-format", "json"]


def call(tid, prompt, tag, cfg, timeout=None):
    cmd = command(cfg)
    clean = os.path.join(store.home(), "builder-cwd")  # no CLAUDE.md, no project hooks
    os.makedirs(clean, exist_ok=True)
    env = dict(os.environ, SUPER_COMPACT_BUILDER_RUNNING="1")
    t0 = time.time()
    try:
        p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8",
                           cwd=clean, env=env, timeout=timeout or cfg["builder_timeout"])
    except subprocess.TimeoutExpired:
        raise BuilderError(f"builder timed out at {tag}")
    except OSError as e:
        raise BuilderError(f"builder could not start ({cmd[0]}): {e}")
    out = p.stdout or ""
    store.write_atomic(store.path(tid, "raw", f"{tag}.txt"), out)
    rec = {"tag": tag, "ts": store.now(), "secs": round(time.time() - t0, 1), "rc": p.returncode,
           "prompt_chars": len(prompt)}
    result = out
    try:
        d = json.loads(out)
        if isinstance(d, dict) and "result" in d:
            result = d.get("result") or ""
            u = d.get("usage") or {}
            rec.update(cost=d.get("total_cost_usd"), out_tokens=u.get("output_tokens"), error=d.get("is_error"))
            if d.get("is_error"):
                p.returncode = p.returncode or 1
    except json.JSONDecodeError:
        pass
    store.append_jsonl(store.path(tid, "build-log.jsonl"), [rec])
    if p.returncode != 0:
        raise BuilderError(f"builder failed at {tag} (rc={p.returncode}): {(p.stderr or result)[:500]}")
    return result


def extract_json(text):
    m = re.search(r"```json\s*(.*?)```", text, re.S)
    if m:
        return json.loads(m.group(1))
    s, e = text.find("{"), text.rfind("}")
    return json.loads(text[s:e + 1] if s >= 0 and e > s else text)


def call_json(tid, prompt, tag, cfg, timeout=None):
    text = call(tid, prompt, tag, cfg, timeout)
    try:
        return extract_json(text)
    except json.JSONDecodeError as err:
        fixed = call(tid, REPAIR_PROMPT.format(err=err, text=text), tag + "-repair", cfg, timeout)
        try:
            return extract_json(fixed)
        except json.JSONDecodeError as err2:
            raise BuilderError(f"builder output is not valid JSON at {tag}: {err2}")


REPAIR_PROMPT = """The JSON below fails to parse ({err}). Fix only the syntax (escape quotes, add missing commas); do not change any content. Output only the corrected JSON in a ```json fenced block.

{text}"""

DELTA_PROMPT = """You maintain a goal-oriented context graph of a long working session between a user and an AI agent. The graph grows by deltas: you see the current graph and the new segment of the session, and you emit ONLY new nodes and status updates. Nodes are never edited. A future agent with no memory of the session will rely on this graph to resume the work.

## Node schema (JSON)
- id: stable short id, prefixed by type: G (goal), D (decision), T (task), X (dead end), Q (open question). Continue numbering after the existing ids.
- type: "goal" | "decision" | "task" | "dead_end" | "open_question"
- parent: id of the goal or task it serves ("" for a top-level goal)
- title: 12 words or fewer, readable like a commit message
- summary: up to 3 sentences: what, and why
- rejected: list of {{"option": ..., "reason": ...}} ruled out ([] if none)
- status: "open" | "done" | "superseded"
- supersedes: list of ids this node replaces ([] if none)
- relates: list of ids it depends on or connects to ([] if none)
- time: timestamp of the turn where it was settled (YYYY-MM-DDTHH:MM, from the turn headers)
- refs: list of turn ids or ranges, e.g. ["T0123", "T0130-T0140"], plus commit hashes if any

## Rules
- A node never describes a code change line by line (that belongs in a commit); it records goals, decisions, reasons, rejected options, dead ends, open questions and tasks, with the concrete facts (numbers, names, files) later work depends on.
- A changed decision is a NEW node with "supersedes": [old id]; then add a status update setting the old node to "superseded".
- Closing or abandoning a task or question is a status update, not a new node.
- Write titles and summaries in {language}.

## Status review (mandatory)
Go through every node whose status is "open" in the current graph. For each one that this segment completed, abandoned or replaced, add a status update ("done" or "superseded") with a short "reason". An index full of nodes that look open but are not misleads the next agent.
{state_task}
{prior}

## New segment: turns {seg_range}
{segment}

## Output
Output exactly one JSON object in a ```json fenced block, nothing else:
{{"language": "<language of the session, e.g. English>", "nodes": [ ...new nodes... ], "status_updates": [ {{"id": "...", "status": "done|superseded", "time": "...", "refs": [...], "reason": "..."}} ]{state_field}}}
"""

STATE_TASK = """
## State block (this is the last segment before the context is cleared)
Also fill "state" with what the next agent needs to continue without asking:
- current_task: the task in progress at the end of the segment, in 1-3 sentences;
- next_step: the next step the agent or the user declared (or "" if none);
- unvalidated: things done but not yet validated or tested;
- constraints: restrictions the user asked for during the session that are still active (e.g. "do not commit", "ask before spending quota"), worded close to the user's.
Describe the work itself. If the last request is to save context, hand off or run super-compact, that is not the current task: describe the task that was in progress before it.
"""

STATE_FIELD = ', "state": {"current_task": "...", "next_step": "...", "unvalidated": ["..."], "constraints": ["..."]}'

STATE_ONLY_PROMPT = """A working session between a user and an AI agent is about to have its context cleared. Below are its context graph and its last turns. Write the state block the next agent needs to continue without asking. Write in {language}.

{prior}

## Last turns
{segment}

## Output
Output exactly one JSON object in a ```json fenced block, nothing else:
{{"current_task": "...", "next_step": "...", "unvalidated": ["..."], "constraints": ["..."]}}
- current_task: the task in progress, in 1-3 sentences;
- next_step: the next step the agent or the user declared (or "" if none);
- unvalidated: things done but not yet validated or tested;
- constraints: restrictions the user asked for that are still active, worded close to the user's.
Describe the work itself. If the last request is to save context, hand off or run super-compact, that is not the current task: describe the task that was in progress before it.
"""


def prior_block(nodes):
    if not nodes:
        return "## Current graph\n(empty)"
    return "## Current graph (JSON lines, read-only)\n" + "\n".join(json.dumps(n, ensure_ascii=False) for n in nodes)


def language_of(t):
    return t.get("language") or "the language the user writes in"


def delta_prompt(t, nodes, seg_range, segment, want_state):
    return DELTA_PROMPT.format(language=language_of(t), prior=prior_block(nodes), seg_range=seg_range,
                               segment=segment, state_task=STATE_TASK if want_state else "",
                               state_field=STATE_FIELD if want_state else "")


def state_prompt(t, nodes, segment):
    return STATE_ONLY_PROMPT.format(language=language_of(t), prior=prior_block(nodes), segment=segment)
