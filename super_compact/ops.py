"""Core operations behind the CLI: ingest, build, render, checkpoint, handoff, continue, status."""
import json, os, re, subprocess, sys

from . import builder, claude_code, graph, store

PACK_INTRO = """# super-compact: resume package for thread {tid}

Your previous context was cleared; this package replaces it. Continue the work from the state block below: carry on with the current task, do not redo finished work, and respect the active constraints.

- The index lists one node per line (goal, decision, task, dead end, open question). Each node's detail is in `{nodes}/<id>.md`: open only the ones you need.
- Turn ids such as T0123 refer to `{turns}`. For anything the index does not cover, Grep that file; the raw transcripts are listed at the end.
"""


# ---------- thread resolution ----------

def session_args(cwd, session_id=None, transcript=None, prefer=(), exclude=()):
    """Which conversation is "this one". With --session it is given. Without it, only a guess that
    cannot be wrong is accepted: another agent working in the same project writes its own transcript
    there, and picking it would mix its turns into this thread."""
    if session_id:
        return session_id, transcript or claude_code.transcript_for(cwd, session_id)
    cands = [c for c in claude_code.candidates(cwd, store.config()["locate_window"]) if c[0] not in exclude]
    if not cands:
        return None, transcript
    if len(cands) == 1:
        return cands[0][0], transcript or cands[0][1]
    pref = [c for c in cands if c[0] in prefer]
    if len(pref) == 1:
        return pref[0][0], transcript or pref[0][1]
    lines = "\n".join(f"  {sid}  ({p})" for sid, p, _ in cands)
    raise SystemExit(f"several conversations were active in this project recently; pass --session <id>:\n{lines}")


def resolve(cwd, session_id=None, transcript=None, create=True):
    """Thread for this session: the one that already has it; else the project's current thread if a
    handoff is waiting for a successor; else a new thread."""
    cur = store.current_thread(cwd)
    prefer = [x["session_id"] for x in store.load(cur)["sessions"]] if cur else []
    session_id, transcript = session_args(cwd, session_id, transcript, prefer=prefer)
    if not session_id:
        raise SystemExit(f"no Claude Code transcript found for {cwd}; pass --session and --transcript")
    tid = store.find_session(session_id)
    if tid:
        t = store.load(tid)
        s = next(x for x in t["sessions"] if x["session_id"] == session_id)
        if transcript and s.get("transcript_path") != transcript:
            t = store.update(tid, lambda t: store.add_session(t, claude_code.AGENT, session_id, transcript))
        return t
    if not create:
        return None
    tid = cur if cur and os.path.exists(store.path(cur, "handoff.pending")) else store.new_thread(cwd)["id"]
    t = store.update(tid, lambda t: store.add_session(t, claude_code.AGENT, session_id, transcript))
    store.set_current(cwd, tid)
    return t


# ---------- ingest / build / render ----------

def turns(tid):
    return store.read_jsonl(store.path(tid, "turns.jsonl"))


def ingest(t):
    """Append new complete turns from every session transcript (caller holds the thread lock).
    Returns (fresh thread, number of new turns)."""
    t = store.load(t["id"])
    offsets, nxt, added = {}, t["next_turn"], 0
    for s in t["sessions"]:
        p = s.get("transcript_path")
        if not p or not os.path.exists(p):
            continue
        off0 = 0 if os.path.getsize(p) < s["offset"] else s["offset"]  # file replaced or truncated
        new, off = claude_code.read(p, off0)
        for x in new:
            x["id"] = f"T{nxt:04d}"
            x["session"] = s["session_id"][:8]
            nxt += 1
        if new:
            store.append_jsonl(store.path(t["id"], "turns.jsonl"), new)
            store.append_text(store.path(t["id"], "turns.md"), graph.fmt_turns(new))
            added += len(new)
        if off != s["offset"]:
            offsets[s["session_id"]] = off

    def apply(t):
        for x in t["sessions"]:
            if x["session_id"] in offsets:
                x["offset"] = offsets[x["session_id"]]
        t["next_turn"] = nxt
    return store.update(t["id"], apply), added


def unbuilt(t):
    return [x for x in turns(t["id"]) if graph.tid_num(x) > t["built_upto"]]


def chunks(ts, limit):
    out, cur, size = [], [], 0
    for x in ts:
        n = len(graph.fmt_turns([x]))
        if cur and size + n > limit:
            out.append(cur)
            cur, size = [], 0
        cur.append(x)
        size += n
    if cur:
        out.append(cur)
    return out


def events(tid):
    return store.read_jsonl(store.path(tid, "deltas.jsonl"))


def build(t, cfg, want_state=False, timeout=None):
    """Turn unbuilt turns into deltas (one builder call per chunk). Returns the state dict or None."""
    state = None
    parts = chunks(unbuilt(t), cfg["segment_chars"])
    for i, part in enumerate(parts):
        nodes = graph.apply_deltas(events(t["id"]))
        rng = f"{part[0]['id']}–{part[-1]['id']}"
        last = want_state and i == len(parts) - 1
        prompt = builder.delta_prompt(t, nodes, rng, graph.fmt_turns(part), last)
        seq = t["seq"] + 1
        raw = builder.call_json(t["id"], prompt, f"delta-{seq:04d}", cfg, timeout)
        if not isinstance(raw, dict):
            raise builder.BuilderError(f"delta-{seq:04d}: builder output is not a JSON object")
        delta, warnings = graph.validate(raw, nodes)
        ev = {"seq": seq, "ts": store.now(), "turns": [part[0]["id"], part[-1]["id"]], **delta}
        if warnings:
            ev["warnings"] = warnings
        store.append_jsonl(store.path(t["id"], "deltas.jsonl"), [ev])
        lang = raw.get("language").strip() if isinstance(raw.get("language"), str) else ""

        def apply(t, seq=seq, upto=graph.tid_num(part[-1]), lang=lang):
            t["seq"], t["built_upto"] = seq, upto
            if lang and not t.get("language"):
                t["language"] = lang
        t = store.update(t["id"], apply)
        if last and isinstance(raw.get("state"), dict):
            state = raw["state"]
    return state


def render(tid):
    nodes = graph.apply_deltas(events(tid))
    store.write_atomic(store.path(tid, "graph.jsonl"), "".join(json.dumps(n, ensure_ascii=False) + "\n" for n in nodes))
    store.write_atomic(store.path(tid, "index.md"), graph.index_md(nodes) + "\n")
    for n in nodes:
        store.write_atomic(store.path(tid, "nodes", f"{n['id']}.md"), graph.node_md(n))
    return nodes


# ---------- checkpoint ----------

def spawn_background(argv, tid):
    log = open(store.path(tid, "background.log"), "a", encoding="utf-8")  # inherited by the child
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    subprocess.Popen([sys.executable, "-m", "super_compact", *argv], stdout=log, stderr=log,
                     stdin=subprocess.DEVNULL, cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))), **kw)


def checkpoint(cwd, session_id=None, transcript=None, force=False, background=False):
    if os.environ.get("SUPER_COMPACT_BUILDER_RUNNING"):
        return "skipped: running inside the builder"
    cfg = store.config()
    t = resolve(cwd, session_id, transcript)
    if background:
        s = t["sessions"][-1] if not session_id else next(x for x in t["sessions"] if x["session_id"] == session_id)
        argv = ["checkpoint", "--cwd", cwd, "--session", s["session_id"]]
        if s.get("transcript_path"):
            argv += ["--transcript", s["transcript_path"]]
        if force:
            argv.append("--force")
        spawn_background(argv, t["id"])
        return f"checkpoint started in background for thread {t['id']}"
    try:
        with store.lock(t["id"], timeout=0):
            t, n = ingest(t)
            pending = unbuilt(t)
            size = len(graph.fmt_turns(pending)) if pending else 0
            if not pending:
                return f"thread {t['id']}: nothing new ({n} turns ingested)"
            if size < cfg["checkpoint_min_chars"] and not force:
                return (f"thread {t['id']}: {n} turns ingested; {size} chars unbuilt, below "
                        f"checkpoint_min_chars={cfg['checkpoint_min_chars']} (use --force)")
            try:
                build(t, cfg)
            except builder.BuilderError as e:
                render(t["id"])
                return f"thread {t['id']}: {n} turns ingested; build failed, turns kept for the next run: {e}"
            t = store.load(t["id"])
            nodes = render(t["id"])
            return f"thread {t['id']}: {n} turns ingested, built up to T{t['built_upto']:04d}, {len(nodes)} nodes"
    except store.LockTimeout:
        return f"thread {t['id']}: another checkpoint is running; skipped"


# ---------- handoff ----------

HANDOFF_CALL = re.compile(r"super[-_]compact(\.py)?\b.*\bhandoff\b|/super-compact:handoff")


def is_handoff_request(ts, i):
    """User turn i only asks for the handoff: a /super-compact command, or its next tool call runs it."""
    if ts[i]["text"].startswith("/super-compact:"):
        return True
    for x in ts[i + 1:]:
        if x["kind"] == "user":
            return False
        if x["kind"] == "tool":
            return bool(HANDOFF_CALL.search(x["text"]))
    return False


def last_user(ts):
    for i in range(len(ts) - 1, -1, -1):
        if ts[i]["kind"] == "user" and not is_handoff_request(ts, i):
            return ts[i]
    return None


def touched_files(ts):
    seen = []
    for x in ts:
        f = x.get("file_path")
        if x["kind"] == "tool" and f and x.get("tool") in ("Edit", "Write", "NotebookEdit", "MultiEdit"):
            if f in seen:
                seen.remove(f)
            seen.append(f)
    return seen[-30:]


def tail_turns(ts, limit):
    out, size = [], 0
    for x in reversed(ts):
        n = len(graph.fmt_turns([x]))
        if out and size + n > limit:
            break
        out.append(x)
        size += n
    return list(reversed(out))


def state_md(t, ts, state, degraded):
    since = t.get("last_handoff_turn", 0)
    seg = [x for x in ts if graph.tid_num(x) > since]
    lu = last_user(ts)
    out = [f"## State at handoff ({store.now()})"]
    if degraded:
        out.append(f"\n> Degraded handoff: {degraded}. The index may lag behind; the tail below is longer to compensate.")
    st = state or {}
    out.append("\n**Current task:** " + (st.get("current_task") or "(not available: read the tail)"))
    out.append("\n**Next step:** " + (st.get("next_step") or "(none declared)"))
    out.append("\n**Last user request (" + (lu["id"] if lu else "-") + "), verbatim:**\n")
    out.append("\n".join("> " + line for line in (lu["text"] if lu else "(none)").splitlines()))
    for title, key in (("Done but not validated", "unvalidated"), ("Active constraints from the user", "constraints")):
        items = [str(i) for i in st.get(key) or [] if str(i).strip()]
        out.append(f"\n**{title}:**")
        out.append("\n".join(f"- {i}" for i in items) if items else "- (none recorded)")
    files = touched_files(seg)
    out.append("\n**Files edited in the last stretch:**")
    out.append("\n".join(f"- {f}" for f in files) if files else "- (none)")
    return "\n".join(out) + "\n"


def handoff(cwd, session_id=None, transcript=None, timeout=None):
    cfg = store.config()
    t = resolve(cwd, session_id, transcript)
    tid = t["id"]
    degraded = None
    state = None
    try:
        with store.lock(tid, timeout=cfg["lock_timeout"]):
            t, _ = ingest(t)
            ts = turns(tid)
            try:
                if unbuilt(t):
                    state = build(t, cfg, want_state=True, timeout=timeout)
                elif ts:
                    nodes = graph.apply_deltas(events(tid))
                    seg = graph.fmt_turns(tail_turns(ts, cfg["tail_chars"]))
                    state = builder.call_json(tid, builder.state_prompt(t, nodes, seg), f"state-{t['seq']:04d}-{store.now().replace(':', '')}", cfg, timeout)
            except builder.BuilderError as e:
                degraded = str(e)
            t = store.load(tid)
            render(tid)
            write_handoff(t, ts, state, degraded, cfg, session_id)
    except store.LockTimeout:
        degraded = "another checkpoint held the lock; nothing new was ingested"
        t = store.load(tid)
        render(tid)
        write_handoff(t, turns(tid), None, degraded, cfg, session_id)
    return t, degraded


def write_handoff(t, ts, state, degraded, cfg, session_id):
    tid = t["id"]
    store.write_atomic(store.path(tid, "state.md"), state_md(t, ts, state, degraded))
    limit = cfg["degraded_tail_chars"] if degraded else cfg["tail_chars"]
    tail = tail_turns(ts, limit)
    rng = f"{tail[0]['id']}–{tail[-1]['id']}" if tail else "(empty)"
    store.write_atomic(store.path(tid, "tail.md"), f"## Last turns before the handoff ({rng})\n{graph.fmt_turns(tail)}")
    def apply(t):
        if ts:
            t["last_handoff_turn"] = graph.tid_num(ts[-1])
        t["last_handoff"] = store.now()
    t = store.update(tid, apply)
    store.write_json(store.path(tid, "handoff.pending"),
                     {"thread": tid, "session_id": session_id or (t["sessions"][-1]["session_id"] if t["sessions"] else None),
                      "ts": store.now(), "degraded": degraded})


# ---------- continue ----------

def read_text(p):
    if not os.path.exists(p):
        return ""
    with open(p, encoding="utf-8") as f:
        return f.read()


def package(tid):
    t = store.load(tid)
    intro = PACK_INTRO.format(tid=tid, nodes=store.path(tid, "nodes"), turns=store.path(tid, "turns.md"))
    state = read_text(store.path(tid, "state.md")) or "## State\n(no handoff recorded yet: read the tail)\n"
    index = read_text(store.path(tid, "index.md")).strip() or "(empty)"
    tail = read_text(store.path(tid, "tail.md"))
    paths = "## Transcripts of this thread (for Grep)\n" + "\n".join(
        f"- {s['agent']} {s['session_id']}: {s.get('transcript_path')}" for s in t["sessions"])
    return intro, state, f"## Index\n{index}\n", tail, paths + "\n"


def cont(cwd, thread=None, session_id=None, transcript=None, fmt="prompt", max_chars=None, link=True):
    tid = thread or (store.find_session(session_id) if session_id else None) or store.current_thread(cwd)
    if not tid:
        raise SystemExit("no super-compact thread for this project (run checkpoint or handoff first)")
    if link:
        pending = store.path(tid, "handoff.pending")
        hp = store.read_json(pending)
        if hp:
            # the successor is the conversation that did not write the handoff
            sid, path = session_args(cwd, session_id, transcript, exclude=[hp.get("session_id")])
            if sid and sid != hp.get("session_id") and store.find_session(sid) in (None, tid):
                store.update(tid, lambda t: store.add_session(t, claude_code.AGENT, sid, path))
                os.remove(pending)
        store.set_current(cwd, tid)
    intro, state, index, tail, paths = package(tid)
    full = "\n".join([intro, state, index, tail, paths])
    out = full
    if fmt == "file" or (max_chars and len(full) > max_chars):
        p = store.path(tid, "continue.md")
        store.write_atomic(p, full)
        out = "\n".join([intro, state, f"## Read this first\nThe rest of the package (index, last turns, transcript paths) is in `{p}`. Read that file before doing anything else.\n"])
    return out


# ---------- inspection ----------

def status(cwd, thread=None):
    tid = thread or store.current_thread(cwd)
    if not tid:
        return "no active thread for this project"
    t = store.load(tid)
    ts = turns(tid)
    nodes = graph.apply_deltas(events(tid))
    by = {}
    for n in nodes:
        by[n["status"]] = by.get(n["status"], 0) + 1
    lines = [f"thread    {tid}", f"cwd       {t['cwd']}", f"language  {t.get('language') or '-'}"]
    for s in t["sessions"]:
        p = s.get("transcript_path")
        size = os.path.getsize(p) if p and os.path.exists(p) else 0
        pct = f"{100 * s['offset'] / size:.0f}%" if size else "-"
        lines.append(f"session   {s['agent']} {s['session_id']} read {pct} of {size} bytes")
    lines.append(f"turns     {len(ts)} ingested, built up to T{t['built_upto']:04d}, {len([x for x in ts if graph.tid_num(x) > t['built_upto']])} unbuilt")
    lines.append(f"deltas    {t['seq']} (last {events(tid)[-1]['ts'] if t['seq'] else '-'})")
    lines.append(f"nodes     {len(nodes)} " + " ".join(f"{k}={v}" for k, v in sorted(by.items())))
    hp = store.read_json(store.path(tid, "handoff.pending"))
    lines.append("handoff   " + (f"pending since {hp['ts']}" + (f" (degraded: {hp['degraded']})" if hp.get("degraded") else "") if hp else "none pending"))
    return "\n".join(lines)


def show(cwd, node_id, thread=None):
    tid = thread or store.current_thread(cwd)
    p = store.path(tid, "nodes", f"{node_id}.md") if tid else ""
    if not tid or not os.path.exists(p):
        raise SystemExit(f"node {node_id} not found")
    return read_text(p)


def threads(cwd):
    cur = store.current_thread(cwd)
    out = []
    for tid in store.all_threads():
        t = store.load(tid)
        mark = "*" if tid == cur else " "
        out.append(f"{mark} {tid}  {len(t['sessions'])} session(s)  T{t['next_turn'] - 1:04d}  {t['cwd']}")
    return "\n".join(out) or "no threads"


def link(cwd, session_id, transcript=None, thread=None):
    tid = thread or store.current_thread(cwd)
    if not tid:
        raise SystemExit("no thread to link to (pass --thread)")
    other = store.find_session(session_id)
    if other and other != tid:
        raise SystemExit(f"session {session_id} already belongs to thread {other}")
    _, transcript = session_args(cwd, session_id, transcript)
    store.update(tid, lambda t: store.add_session(t, claude_code.AGENT, session_id, transcript))
    store.set_current(cwd, tid)
    return f"session {session_id} linked to thread {tid}"


def rebuild(tid):
    if not os.path.exists(store.thread_file(tid)):
        raise SystemExit(f"thread {tid} not found")
    nodes = render(tid)
    return f"thread {tid}: {len(nodes)} nodes rendered from {len(events(tid))} deltas"
