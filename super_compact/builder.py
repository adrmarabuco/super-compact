"""Builder: an external LLM command that turns (current graph + new segment) into a delta.

The command reads the prompt on stdin and writes the answer on stdout. If stdout is a JSON object
with "result" (as `claude -p --output-format json` prints), that field is the answer; otherwise the
whole stdout is. Raw output is saved before parsing.

Deltas come back as JSON lines (one node or status update per line), so a syntax slip costs one line,
not the whole answer: broken lines get a cheap local fix, then one small repair call with only them.

The builder runs with SUPER_COMPACT_BUILDER_RUNNING=1 so the agent hooks it may trigger can no-op.

Who writes: a cheap model of the agent that triggered the save, through that agent's own CLI and
quota (`claude -p` for Claude Code, `codex exec` for Codex), never the main agent itself. The model
comes from the config; if the CLI refuses it, the call falls back to the CLI's active model and says
so. Every progress line, the status and the build log name the writer, so quota use is never silent.
"""
import json, os, re, shlex, subprocess, time
try:
    import tomllib
except ImportError:  # Python < 3.11
    tomllib = None

from . import store

SYSTEM = "You are a careful technical note-taker. Follow the output format exactly."


class BuilderError(Exception):
    pass


AGENT_CLI = {"claude-code": ("claude_model", "claude -p", "Anthropic"),
             "codex": ("codex_model", "codex exec", "OpenAI")}
# How the CLIs refuse a model (verified 2026-11-27 with a nonexistent model):
#   claude -p:   stderr "[claude-code:unrecognized_model] ...", result "There's an issue with the selected
#                model (<id>). It may not exist or you may not have access to it."
#   codex exec:  stderr "ERROR: The '<id>' model is not supported when using Codex with a ChatGPT account."
MODEL_REFUSED = re.compile(
    r"unrecognized_model|issue with the selected model|"
    r"model\b.{0,80}\b(not found|not available|unavailable|does not exist|doesn't exist|may not exist|invalid|"
    r"unknown|not supported|unsupported|no access|not allowed|not enabled)|\b(unknown|invalid|unsupported) model",
    re.I | re.S)


def custom_command():
    cmd = os.environ.get("SUPER_COMPACT_BUILDER")
    return cmd if cmd is not None else None


def for_agent(cfg, agent, say=None):
    """The config a save or compact runs with: which agent's CLI writes, and where notices go."""
    return dict(cfg, writer_agent=agent if agent in AGENT_CLI else "claude-code", say=say)


def active_model(agent):
    """The model the agent's CLI uses when none is passed (best effort, for labels only)."""
    if agent == "codex":
        p = os.path.join(os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex"), "config.toml")
        try:
            if tomllib:
                with open(p, "rb") as f:
                    return tomllib.load(f).get("model")
        except (OSError, ValueError):
            return None
    return None


def writer(cfg):
    """Who writes, as {agent, model, cli, quota, label}; model None means the CLI's active model."""
    custom = custom_command() or cfg.get("builder")
    agent = cfg.get("writer_agent") or "claude-code"
    key, cli, quota = AGENT_CLI[agent]
    if custom:
        argv = command(cfg, None, "-")
        name = " ".join(os.path.basename(x) for x in argv[:2])
        return {"agent": agent, "model": None, "cli": "custom", "quota": None, "label": f"custom builder ({name})"}
    if cfg.get("fallback"):
        active = cfg.get("active_model") or active_model(agent)
        return {"agent": agent, "model": None, "cli": cli, "quota": quota,
                "label": f"{active or 'the active model'} via {cli} (fallback: {cfg['fallback']} unavailable)"}
    model = os.environ.get("SUPER_COMPACT_MODEL") or cfg[key]
    return {"agent": agent, "model": model, "cli": cli, "quota": quota, "label": f"{model} via {cli}"}


def command(cfg, model, last_message=None):
    """argv for one builder call. `model` None lets the agent's CLI use its active model."""
    custom = custom_command() or cfg.get("builder")
    if custom:
        if isinstance(custom, list):
            return list(custom)
        custom = custom.strip()
        return json.loads(custom) if custom.startswith("[") else shlex.split(custom, posix=os.name != "nt")
    if (cfg.get("writer_agent") or "claude-code") == "codex":
        cmd = ["codex", "exec", "-", "--ephemeral", "--sandbox", "read-only", "--skip-git-repo-check",
               "--color", "never", "-c", 'model_reasoning_effort="low"', "-o", last_message]
        return cmd + (["-m", model] if model else [])
    cmd = ["claude", "-p", "--tools", "", "--strict-mcp-config", "--disable-slash-commands",
           "--setting-sources", "", "--system-prompt", SYSTEM, "--output-format", "json"]
    if model:
        cmd += ["--model", model]
    if cfg.get("effort"):
        cmd += ["--effort", cfg["effort"]]
    return cmd


def run_once(tid, prompt, tag, cfg, model, timeout):
    """One subprocess run. Returns (rc, result text, error text, log record)."""
    last = store.path(tid, "raw", f"{tag}.last-message.txt")
    cmd = command(cfg, model, last)
    clean = os.path.join(store.home(), "builder-cwd")  # no CLAUDE.md, no project hooks
    os.makedirs(clean, exist_ok=True)
    os.makedirs(os.path.dirname(last), exist_ok=True)
    env = dict(os.environ, SUPER_COMPACT_BUILDER_RUNNING="1")
    t0 = time.time()
    try:
        p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8",
                           cwd=clean, env=env, timeout=timeout or cfg["builder_timeout"], **store.NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise BuilderError(f"builder timed out at {tag}")
    except OSError as e:
        raise BuilderError(f"builder could not start ({cmd[0]}): {e}")
    out = p.stdout or ""
    store.write_atomic(store.path(tid, "raw", f"{tag}.txt"), out)
    w = writer(cfg)
    rec = {"tag": tag, "ts": store.now(), "secs": round(time.time() - t0, 1), "rc": p.returncode,
           "prompt_chars": len(prompt), "agent": w["agent"], "writer": model or f"active:{cfg.get('active_model') or active_model(w['agent']) or '?'}"}
    result, rc = out, p.returncode
    if "-o" in cmd and os.path.exists(last):  # codex exec: the final message is in the -o file
        with open(last, encoding="utf-8") as f:
            result = f.read()
    try:
        d = json.loads(out)
        if isinstance(d, dict) and "result" in d:
            result = d.get("result") or ""
            u = d.get("usage") or {}
            rec.update(cost=d.get("total_cost_usd"), out_tokens=u.get("output_tokens"), error=d.get("is_error"))
            used = list((d.get("modelUsage") or {}).keys())
            if used:
                rec["writer"] = used[0] if model else f"active:{used[0]}"
                if not model:
                    cfg["active_model"] = used[0]
            if d.get("is_error"):
                rc = rc or 1
    except json.JSONDecodeError:
        pass
    store.append_jsonl(store.path(tid, "build-log.jsonl"), [rec])
    return rc, result, (p.stderr or "") + "\n" + (result if rc else ""), rec


def call(tid, prompt, tag, cfg, timeout=None):
    """Run the writer. If the CLI refuses the configured model, fall back to its active model for the
    rest of this run (cfg is shared by the run's calls) and say so."""
    w = writer(cfg)
    rc, result, err, rec = run_once(tid, prompt, tag, cfg, w["model"], timeout)
    if rc != 0 and w["model"] and MODEL_REFUSED.search(err):
        cfg["fallback"] = w["model"]
        rc, result, err, rec = run_once(tid, prompt, tag + "-fallback", cfg, None, timeout)
        notice = (f"super-compact: {w['model']} is not available to {w['cli']}; writing with "
                  f"{writer(cfg)['label'].split(' via ')[0]} instead. Set another with `super-compact config "
                  f"{AGENT_CLI[w['agent']][0]} <model>`.")
        store.append_jsonl(store.path(tid, "build-log.jsonl"), [{"tag": tag, "ts": store.now(), "notice": notice}])
        if cfg.get("say"):
            cfg["say"](notice)
    if rc != 0:
        raise BuilderError(f"builder failed at {tag} (rc={rc}): {err.strip()[:500]}")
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


FENCE = re.compile(r"```(?:jsonl|json)?\s*\n(.*?)```", re.S)


def local_fix(line):
    """Common one-character slips seen in real builder output (e.g. `"; "` between fields)."""
    return re.sub(r'"\s*;\s*"', '", "', line)


def parse_lines(text):
    """Parse a JSON-lines answer. Returns (records, bad_lines). Also accepts one JSON object."""
    m = FENCE.search(text)
    body = m.group(1) if m else text
    try:
        whole = json.loads(body)
        if isinstance(whole, dict):
            return [whole], []
    except json.JSONDecodeError:
        pass
    recs, bad = [], []
    for line in body.splitlines():
        line = line.strip().rstrip(",")
        if not line or line in ("[", "]"):
            continue
        for cand in (line, local_fix(line)):
            try:
                recs.append(json.loads(cand))
                break
            except json.JSONDecodeError:
                continue
        else:
            bad.append(line)
    return recs, bad


def to_delta(recs):
    """JSON-lines records (or one legacy object) -> {"language", "nodes", "status_updates", "state"}."""
    d = {"nodes": [], "status_updates": []}
    for r in recs:
        if not isinstance(r, dict):
            continue
        if "nodes" in r or "status_updates" in r:  # legacy single-object answer
            d["nodes"] += r.get("nodes") or []
            d["status_updates"] += r.get("status_updates") or []
            for k in ("language", "state"):
                if k in r:
                    d[k] = r[k]
        elif "node" in r:
            d["nodes"].append(r["node"])
        elif "status" in r and isinstance(r["status"], dict):
            d["status_updates"].append(r["status"])
        elif "language" in r:
            d["language"] = r["language"]
        elif "state" in r:
            d["state"] = r["state"]
    return d


def call_delta(tid, prompt, tag, cfg, timeout=None):
    """Delta call. Returns (delta dict, warnings)."""
    recs, bad = parse_lines(call(tid, prompt, tag, cfg, timeout))
    warnings = []
    if bad:
        fixed, still = parse_lines(call(tid, LINE_REPAIR_PROMPT.format(lines="\n".join(bad)), tag + "-repair", cfg, timeout))
        recs += fixed
        warnings += [f"unparseable line dropped: {b[:160]}" for b in still]
    if not recs:
        raise BuilderError(f"builder output has no parseable record at {tag}")
    return to_delta(recs), warnings


LINE_REPAIR_PROMPT = """Each line below should be one JSON object but fails to parse. Fix only the syntax of each line (escape quotes, commas instead of semicolons, missing brackets); do not change any content. Output the corrected lines, one JSON object per line, in a ```jsonl fenced block, nothing else.

{lines}"""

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
Output JSON lines in a ```jsonl fenced block, nothing else: one JSON object per line, each on a single line.
{{"language": "<language of the session, e.g. English>"}}
{{"node": {{"id": "...", "type": "...", "parent": "...", "title": "...", "summary": "...", "status": "...", "time": "...", "refs": ["..."]}}}}
{{"status": {{"id": "...", "status": "done|superseded", "time": "...", "refs": ["..."], "reason": "..."}}}}{state_field}
Write one "node" line per new node and one "status" line per status update. Leave out "rejected", "supersedes" and "relates" when they would be empty.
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

STATE_FIELD = '\n{"state": {"current_task": "...", "next_step": "...", "unvalidated": ["..."], "constraints": ["..."]}}'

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
