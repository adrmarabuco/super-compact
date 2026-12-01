"""Core operations behind the CLI: ingest, build, render, checkpoint, handoff, continue, status."""
import json, os, re, subprocess, sys, time

from . import builder, claude_code, codex, graph, statusfile, store

ADAPTERS = {claude_code.AGENT: claude_code, codex.AGENT: codex}

PACK_INTRO = """# super-compact: resume package for thread {tid}

Your previous context was cleared; this package replaces it. Use the latest recorded progress below: carry on with the current task, do not redo finished work, and respect the active constraints.

- The index lists one node per line (goal, decision, task, dead end, open question). Each node's detail is in `{nodes}/<id>.md`: open only the ones you need.
- Turn ids such as T0123 refer to `{turns}`. For anything the index does not cover, Grep that file; the raw transcripts are listed at the end.
"""


# ---------- thread resolution ----------

def session_args(cwd, session_id=None, transcript=None, prefer=(), exclude=(), *, agent=claude_code.AGENT):
    """Which conversation is "this one". With --session it is given. Without it, only a guess that
    cannot be wrong is accepted: another agent working in the same project writes its own transcript
    there, and picking it would mix its turns into this thread."""
    if agent == codex.AGENT:
        return codex.locate(cwd, session_id, transcript)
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


def resolve(cwd, session_id=None, transcript=None, create=True, *, agent=claude_code.AGENT):
    """Thread for this session: the one that already has it; else the project's current thread if a
    handoff is waiting for a successor; else a new thread."""
    cur = store.current_thread(cwd)
    prefer = [x["session_id"] for x in store.load(cur)["sessions"]] if cur else []
    session_id, transcript = session_args(cwd, session_id, transcript, prefer=prefer, agent=agent)
    if not session_id:
        raise SystemExit(f"no Claude Code transcript found for {cwd}; pass --session and --transcript")
    tid = store.find_session(session_id)
    if tid:
        t = store.load(tid)
        s = next(x for x in t["sessions"] if x["session_id"] == session_id)
        if s["agent"] != agent:
            raise SystemExit(f"session {session_id} is registered as {s['agent']}")
        if transcript and s.get("transcript_path") != transcript:
            t = store.update(tid, lambda t: store.add_session(t, agent, session_id, transcript))
        return t
    if not create:
        return None
    tid = cur if agent == claude_code.AGENT and cur and os.path.exists(store.path(cur, "handoff.pending")) else store.new_thread(cwd)["id"]
    t = store.update(tid, lambda t: store.add_session(t, agent, session_id, transcript))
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
        new, off = ADAPTERS[s.get("agent", claude_code.AGENT)].read(p, off0)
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
    t = store.update(t["id"], apply)
    statusfile.publish(t["id"])
    return t, added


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


def secs_per_char(tid):
    """Builder speed measured on this machine (all threads' logs), for time estimates."""
    rates = []
    for other in store.all_threads()[-10:]:
        for r in store.read_jsonl(store.path(other, "build-log.jsonl")):
            if r.get("rc") == 0 and r.get("prompt_chars", 0) > 20000 and not r["tag"].endswith("repair"):
                rates.append(r["secs"] / r["prompt_chars"])
    return sorted(rates)[len(rates) // 2] if rates else 0.0006


def fmt_secs(s):
    s = int(s)
    return f"{s // 60} min {s % 60:02d} s" if s >= 60 else f"{s} s"


def say(msg, out):
    if out:
        print(msg, file=out, flush=True)


def set_progress(tid, **kw):
    if kw:
        store.write_json(store.path(tid, "progress.json"),
                         {"pid": os.getpid(), "updated": store.now(), "started_epoch": time.time(), **kw})
    elif os.path.exists(store.path(tid, "progress.json")):
        os.remove(store.path(tid, "progress.json"))
    statusfile.publish(tid)


def build(t, cfg, want_state=False, timeout=None, out=None):
    """Turn unbuilt turns into deltas (one builder call per chunk). Returns the state dict or None.
    With `out`, prints one line per step; always keeps progress.json current for `status`."""
    state = None
    parts = chunks(unbuilt(t), cfg["segment_chars"])
    if not parts:
        return None
    rate = secs_per_char(t["id"])
    sizes = [len(graph.fmt_turns(p)) + 8000 for p in parts]  # + prompt and graph overhead
    w = builder.writer(cfg)
    quota = f" ({w['quota']} quota)" if w["quota"] else ""
    say(f"super-compact: {sum(len(p) for p in parts)} turns to record, {len(parts)} call(s) to "
        f"{w['label']}{quota}, about {fmt_secs(rate * sum(sizes))}", out)
    started = time.time()
    try:
        for i, part in enumerate(parts):
            nodes = graph.apply_deltas(events(t["id"]))
            rng = f"{part[0]['id']}–{part[-1]['id']}"
            last = want_state and i == len(parts) - 1
            prompt = builder.delta_prompt(t, nodes, rng, graph.fmt_turns(part), last)
            seq = t["seq"] + 1
            eta = rate * sum(sizes[i:])
            set_progress(t["id"], step=i + 1, steps=len(parts), turns=rng, started=store.now(),
                         eta_secs=round(eta), writer=builder.writer(cfg)["label"])
            say(f"[{i + 1}/{len(parts)}] {rng} ({len(prompt) // 1000}k chars)…", out)
            t0 = time.time()
            raw, warnings = builder.call_delta(t["id"], prompt, f"delta-{seq:04d}", cfg, timeout)
            delta, more = graph.validate(raw, nodes)
            warnings += more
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
            say(f"[{i + 1}/{len(parts)}] done in {fmt_secs(time.time() - t0)}: {len(delta['nodes'])} new nodes, "
                f"{len(delta['status_updates'])} status updates" + (f", {len(warnings)} warnings" if warnings else ""), out)
    finally:
        set_progress(t["id"])
    say(f"super-compact: recorded up to T{t['built_upto']:04d} in {fmt_secs(time.time() - started)}", out)
    return state


def render(tid):
    nodes = graph.apply_deltas(events(tid))
    store.write_atomic(store.path(tid, "graph.jsonl"), "".join(json.dumps(n, ensure_ascii=False) + "\n" for n in nodes))
    store.write_atomic(store.path(tid, "index.md"), graph.index_md(nodes) + "\n")
    for n in nodes:
        store.write_atomic(store.path(tid, "nodes", f"{n['id']}.md"), graph.node_md(n))
    return nodes


# ---------- checkpoint ----------

def spawn_background(argv):
    """Detached child with no console window (a console-less child would make claude.exe open one)."""
    os.makedirs(os.path.join(store.home(), "logs"), exist_ok=True)
    with open(os.path.join(store.home(), "logs", "background.log"), "a", encoding="utf-8") as log:
        if os.name == "nt":
            kw = {"creationflags": store.NO_WINDOW["creationflags"] | subprocess.CREATE_NEW_PROCESS_GROUP}
        else:
            kw = {"start_new_session": True}
        subprocess.Popen([sys.executable, "-m", "super_compact", *argv], stdout=log, stderr=log,
                         stdin=subprocess.DEVNULL, cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))), **kw)


def save_outcome(error):
    """What the status bar needs of the last build attempt: ok, or a short first-line reason."""
    if error is None:
        return {"ok": True, "at": time.time()}
    lines = str(error).strip().splitlines()
    return {"ok": False, "error": (lines[0] if lines else "unknown error")[:80], "at": time.time()}


def record_save(tid, error):
    """Stores the outcome of a save in thread.json and refreshes the status files."""
    store.update(tid, lambda t: t.__setitem__("last_save", save_outcome(error)))
    statusfile.publish(tid)


def checkpoint(cwd, session_id=None, transcript=None, force=False, background=False, auto=False, out=None, *, agent=claude_code.AGENT):
    if os.environ.get("SUPER_COMPACT_BUILDER_RUNNING"):
        return "skipped: running inside the builder"
    cfg = store.config()
    if background:
        session_id, transcript = session_args(cwd, session_id, transcript, agent=agent)
        argv = ["save", "--cwd", cwd, "--quiet"]
        if agent != claude_code.AGENT:
            argv += ["--agent", agent]
        argv += ["--session", session_id] if session_id else []
        argv += ["--transcript", transcript] if transcript else []
        argv += ["--force"] if force else []
        argv += ["--auto"] if auto else []
        spawn_background(argv)
        return "save started in background"
    t = resolve(cwd, session_id, transcript, agent=agent)
    cfg = builder.for_agent(cfg, agent, lambda m: say(m, out))
    if auto:
        force, cfg = False, dict(cfg, save_min_chars=cfg["auto_save_chars"])
    try:
        with store.lock(t["id"], timeout=0):
            t, n = ingest(t)
            if auto and not cfg["auto_save"]:
                return f"thread {t['id']}: {n} turns ingested (auto_save off: nothing written)"
            pending = unbuilt(t)
            size = len(graph.fmt_turns(pending)) if pending else 0
            if not pending:
                return f"thread {t['id']}: nothing new ({n} turns ingested)"
            if size < cfg["save_min_chars"] and not force:
                return (f"thread {t['id']}: {n} turns ingested; {size} chars unbuilt, below "
                        f"the {cfg['save_min_chars']}-char minimum (use --force)")
            try:
                build(t, cfg, out=out)
            except builder.BuilderError as e:
                record_save(t["id"], str(e))
                render(t["id"])
                return f"thread {t['id']}: {n} turns ingested; build failed, turns kept for the next run: {e}"
            record_save(t["id"], None)
            t = store.load(t["id"])
            nodes = render(t["id"])
            return f"thread {t['id']}: {n} turns ingested, built up to T{t['built_upto']:04d}, {len(nodes)} nodes"
    except store.LockTimeout:
        return f"thread {t['id']}: another save is running ({progress_line(t['id'])}); skipped"


# ---------- handoff ----------

HANDOFF_CALL = re.compile(r"super[-_]compact(\.py)?\"?\s+(compact|handoff)\b|/super-compact:(compact|handoff)\b")


def is_handoff_request(ts, i):
    """User turn i only asks for the handoff: a /super-compact command, or its next tool call runs it."""
    if re.match(r"^(?:/super-compact:|\$super-compact-(?:resume|compact)\b)", ts[i]["text"].lstrip()):
        return True
    for j in range(i + 1, len(ts)):
        x = ts[j]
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
    out = [f"## State at compaction ({store.now()})"]
    if degraded:
        out.append(f"\n> Degraded compaction: {degraded}. The index may lag behind; the tail below is longer to compensate.")
    st = state or {}
    out.append("\n**Current task:** " + (st.get("current_task") or "(not available: read the tail)"))
    out.append("\n**Next step:** " + (st.get("next_step") or "(none declared)"))
    out.append("\n**Last user request (" + (lu["id"] if lu else "-") + "), verbatim:**\n")
    req = lu["text"] if lu else "(none)"
    if len(req) > 3000:
        req = req[:3000] + f" …[+{len(req) - 3000} chars; full text in turns.md at {lu['id']}]"
    out.append("\n".join("> " + line for line in req.splitlines()))
    for title, key in (("Done but not validated", "unvalidated"), ("Active constraints from the user", "constraints")):
        items = [str(i) for i in st.get(key) or [] if str(i).strip()]
        out.append(f"\n**{title}:**")
        out.append("\n".join(f"- {i}" for i in items) if items else "- (none recorded)")
    files = touched_files(seg)
    out.append("\n**Files edited in the last stretch:**")
    out.append("\n".join(f"- {f}" for f in files) if files else "- (none)")
    return "\n".join(out) + "\n"


def wait_lock_timeout(tid, cfg, out):
    """How long a handoff waits for the lock: long while a checkpoint is visibly building."""
    if os.path.exists(store.path(tid, "progress.json")):
        say(f"super-compact: waiting for the running save ({progress_line(tid)})", out)
        return cfg["compact_wait"]
    return cfg["lock_timeout"]


def handoff(cwd, session_id=None, transcript=None, timeout=None, out=None, *, agent=claude_code.AGENT):
    cfg = store.config()
    if agent == codex.AGENT:
        session_id = session_id or os.environ.get("CODEX_THREAD_ID")
    t = resolve(cwd, session_id, transcript, agent=agent)
    cfg = builder.for_agent(cfg, agent, lambda m: say(m, out))
    tid = t["id"]
    degraded = None
    state = None
    try:
        with store.lock(tid, timeout=wait_lock_timeout(tid, cfg, out)):
            t, n = ingest(t)
            ts = turns(tid)
            say(f"super-compact: {n} new turns read", out)
            try:
                if unbuilt(t):
                    state = build(t, cfg, want_state=True, timeout=timeout, out=out)
                elif ts:
                    say(f"super-compact: graph is up to date; writing the state block (1 call to {builder.writer(cfg)['label']})…", out)
                    nodes = graph.apply_deltas(events(tid))
                    seg = graph.fmt_turns(tail_turns(ts, cfg["tail_chars"]))
                    state = builder.call_json(tid, builder.state_prompt(t, nodes, seg), f"state-{t['seq']:04d}-{store.now().replace(':', '')}", cfg, timeout)
            except builder.BuilderError as e:
                degraded = str(e)
            t = store.load(tid)
            render(tid)
            write_handoff(t, ts, state, degraded, cfg, session_id)
    except store.LockTimeout:
        raise SystemExit("Thread is being updated. Retry compact once the save finishes.")
    return t, degraded


def write_handoff(t, ts, state, degraded, cfg, session_id):
    tid = t["id"]
    store.write_atomic(store.path(tid, "state.md"), state_md(t, ts, state, degraded))
    limit = cfg["degraded_tail_chars"] if degraded else cfg["tail_chars"]
    tail = tail_turns(ts, limit)
    rng = f"{tail[0]['id']}–{tail[-1]['id']}" if tail else "(empty)"
    store.write_atomic(store.path(tid, "tail.md"), f"## Last turns before the compaction ({rng})\n{graph.fmt_turns(tail)}")
    def apply(t):
        if ts:
            t["last_handoff_turn"] = graph.tid_num(ts[-1])
        t["last_handoff_seq"] = t["seq"]
        t["last_handoff"] = store.now()
        t["last_save"] = save_outcome(degraded)
    t = store.update(tid, apply)
    store.write_json(store.path(tid, "handoff.pending"),
                     {"thread": tid, "session_id": session_id or (t["sessions"][-1]["session_id"] if t["sessions"] else None),
                      "ts": store.now(), "degraded": degraded})
    statusfile.publish(tid, ts)


# ---------- continue ----------

def read_text(p):
    if not os.path.exists(p):
        return ""
    with open(p, encoding="utf-8") as f:
        return f.read()


def package(tid):
    t = store.load(tid)
    intro = PACK_INTRO.format(tid=tid, nodes=store.path(tid, "nodes"), turns=store.path(tid, "turns.md"))
    state = read_text(store.path(tid, "state.md"))
    history = events(tid)
    nodes = graph.apply_deltas(history)
    ts = turns(tid)
    index = graph.index_md(nodes) or "(empty)"
    seq = t.get("last_handoff_seq")
    latest = graph.tid_num(ts[-1]) if ts else 0
    current = state and seq == t["seq"] and latest == t.get("last_handoff_turn", 0)
    if not current:
        request = last_user(ts)
        lines = ["## Latest recorded progress"]
        if request:
            lines.append(f"Last user request ({request['id']}): {preview(request['text'], 1000)}")
        changed = {item["id"] for event in history if seq is None or event["seq"] > seq
                   for item in event["nodes"] + event["status_updates"]}
        for node in nodes:
            if node["id"] in changed:
                lines.append(f"- {node['id']} [{node['status']}] {node['title']}")
        lines.append(f"Graph through T{t['built_upto']:04d}.")
        if latest > t["built_upto"]:
            lines.append(f"Turns T{t['built_upto'] + 1:04d} through T{latest:04d} await processing.")
        if state:
            lines.extend(["", "## Historical snapshot (later progress above takes precedence)", state])
        state = "\n".join(lines)
    cfg = store.config()
    limit = cfg["degraded_tail_chars"] if latest > t["built_upto"] else cfg["tail_chars"]
    tail = "## Last turns recorded\n" + graph.fmt_turns(tail_turns(ts, limit))
    paths = "## Transcripts of this thread (for Grep)\n" + "\n".join(
        f"- {s['agent']} {s['session_id']}: {s.get('transcript_path')}" for s in t["sessions"])
    return intro, state, f"## Index\n{index}\n", tail, paths + "\n"


def cont(cwd, thread=None, session_id=None, transcript=None, fmt="prompt", max_chars=None, link=True, *, agent=claude_code.AGENT):
    if agent == codex.AGENT and link:
        session_id, transcript = session_args(cwd, session_id, transcript, agent=agent)
    tid = thread or (store.find_session(session_id) if session_id else None) or store.current_thread(cwd)
    if not tid:
        raise SystemExit("no super-compact thread for this project (run checkpoint or handoff first)")
    try:
        with store.lock(tid, timeout=store.config()["lock_timeout"]):
            return resume_locked(cwd, tid, session_id, transcript, fmt, max_chars, link, agent)
    except store.LockTimeout:
        raise SystemExit("Thread is being updated. Retry resume once the save finishes.")


def resume_locked(cwd, tid, session_id, transcript, fmt, max_chars, link, agent):
    consume = None
    if link and agent == codex.AGENT:
        link_session(cwd, session_id, transcript, tid, agent=agent)
        pending = store.path(tid, "handoff.pending")
        hp = store.read_json(pending)
        if hp and session_id != hp.get("session_id"):
            consume = pending
    elif link:
        pending = store.path(tid, "handoff.pending")
        hp = store.read_json(pending)
        if hp:
            # the successor is the conversation that did not write the handoff
            sid, path = session_args(cwd, session_id, transcript, exclude=[hp.get("session_id")])
            if sid and sid != hp.get("session_id") and store.find_session(sid) in (None, tid):
                store.update(tid, lambda t: store.add_session(t, claude_code.AGENT, sid, path))
                consume = pending
        store.set_current(cwd, tid)
    intro, state, index, tail, paths = package(tid)
    full = "\n".join([intro, state, index, tail, paths])
    out = full
    if fmt == "file" or (max_chars and len(full) > max_chars):
        p = store.path(tid, "continue.md")
        store.write_atomic(p, full)
        lead = state.partition("\n## Historical snapshot")[0]
        out = "\n".join([intro, lead, f"## Read this first\nThe rest of the package (index, last turns, transcript paths) is in `{p}`. Read that file before doing anything else.\n"])
    if consume:
        os.remove(consume)
    return out


# ---------- agent hooks ----------

def session_start(payload):
    """SessionStart(clear|compact): if this project has a fresh pending handoff, link the new session
    to its thread, consume the handoff and return the resume package (within the injection cap)."""
    if os.environ.get("SUPER_COMPACT_BUILDER_RUNNING") or payload.get("source") not in ("clear", "compact"):
        return ""
    cfg = store.config()
    cwd = payload.get("cwd") or os.getcwd()
    tid = store.current_thread(cwd)
    if not tid or not os.path.exists(store.path(tid, "handoff.pending")):
        return ""
    try:
        with store.lock(tid, timeout=cfg["lock_timeout"]):
            return inject_locked(payload, cfg, cwd, tid)
    except store.LockTimeout:
        return "Thread is being updated. Run resume once the save finishes."


def inject_locked(payload, cfg, cwd, tid):
    hp = store.read_json(store.path(tid, "handoff.pending"))
    if not hp:
        return ""
    try:
        age = time.time() - time.mktime(time.strptime(hp["ts"], "%Y-%m-%dT%H:%M:%S"))
    except (KeyError, ValueError):
        age = 0
    if age > cfg["pending_max_age"]:
        return ""
    sid, path = payload.get("session_id"), payload.get("transcript_path")
    if not sid or store.find_session(sid) not in (None, tid):
        return ""
    store.update(tid, lambda t: store.add_session(t, claude_code.AGENT, sid, path))
    store.set_current(cwd, tid)
    pack = resume_locked(cwd, tid, sid, path, "prompt", cfg["inject_chars"], False, claude_code.AGENT)
    os.remove(store.path(tid, "handoff.pending"))
    if len(pack) > cfg["inject_chars"]:  # even intro + state is too big: keep only the pointer
        p = store.path(tid, "continue.md")
        pack = (pack[:cfg["inject_chars"] - 400] + f"\n…[truncated]\n\n## Read this first\nThe full package is in `{p}`. Read it before doing anything else.\n")

    def injected(t):
        t["last_injected"] = {"session": sid, "ts": store.now(), "chars": len(pack)}
    store.update(tid, injected)
    statusfile.publish(tid)
    return pack


def stop(payload):
    """Stop hook: after each turn, start a background save. It always reads the new turns (so the
    status bar knows what is unsaved) and calls the writer only once `auto_save_chars` are unsaved
    and the auto_save setting is on."""
    if os.environ.get("SUPER_COMPACT_BUILDER_RUNNING") or not payload.get("session_id"):
        return
    checkpoint(payload.get("cwd") or os.getcwd(), payload["session_id"], payload.get("transcript_path"),
               background=True, auto=True)


# ---------- inspection ----------

def progress_line(tid):
    pr = store.read_json(store.path(tid, "progress.json"))
    if not pr:
        return "no build running"
    try:
        elapsed = time.time() - time.mktime(time.strptime(pr["started"], "%Y-%m-%dT%H:%M:%S"))
    except (KeyError, ValueError):
        elapsed = 0
    left = max(0, pr.get("eta_secs", 0) - elapsed)
    who = f", written by {pr['writer']}" if pr.get("writer") else ""
    return f"step {pr['step']}/{pr['steps']} ({pr['turns']}), about {fmt_secs(left)} left{who}"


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
    lines.append(f"building  {progress_line(tid)}")
    cfg = store.config()
    lines.append("writers   " + " · ".join(f"{a}: {builder.writer(builder.for_agent(cfg, a))['label']}" for a in builder.AGENT_CLI))
    hp = store.read_json(store.path(tid, "handoff.pending"))
    lines.append("handoff   " + (f"pending since {hp['ts']}" + (f" (degraded: {hp['degraded']})" if hp.get("degraded") else "") if hp else "none pending"))
    return "\n".join(lines)


def show(cwd, node_id, thread=None):
    tid = thread or store.current_thread(cwd)
    p = store.path(tid, "nodes", f"{node_id}.md") if tid else ""
    if not tid or not os.path.exists(p):
        raise SystemExit(f"node {node_id} not found")
    return read_text(p)


def preview(text, limit):
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def picker_row(t):
    tid = t["id"]
    ts = turns(tid)
    goals = [n for n in graph.apply_deltas(events(tid)) if n["type"] == "goal" and n["status"] != "superseded"]
    goal = next((n for n in reversed(goals) if n["status"] == "open"), goals[-1] if goals else None)
    requests = [x for i, x in enumerate(ts) if x["kind"] == "user" and not is_handoff_request(ts, i)]
    title = requests[0]["text"] if requests else "Untitled thread"
    if goal:
        title = goal["title"]
    request = requests[-1]["text"] if requests else "(no recorded request)"
    activity = next((x["ts"] for x in reversed(ts) if x.get("ts")), t["created"])
    return activity, f"{preview(title, 80)}  ·  {activity}\n   {preview(request, 160)}\n   {tid}"


def threads(cwd, *, project_only=False, picker=False):
    cur = store.current_thread(cwd)
    out = []
    for tid in store.all_threads():
        t = store.load(tid)
        if project_only and tid != cur and store.norm_cwd(t["cwd"]) != store.norm_cwd(cwd):
            continue
        if picker:
            activity, row = picker_row(t)
            out.append((tid == cur, activity, tid, row))
            continue
        mark = "*" if tid == cur else " "
        row = f"{mark} {tid}  {len(t['sessions'])} session(s)  T{t['next_turn'] - 1:04d}  {t['cwd']}"
        if project_only and tid == cur:
            out.insert(0, row)
        else:
            out.append(row)
    if picker:
        out = [f"{i}. {'[active] ' if active else ''}{row}"
               for i, (active, _, _, row) in enumerate(sorted(out, reverse=True), 1)]
    return "\n".join(out) or "no threads"


def link_session(cwd, session_id, transcript=None, thread=None, *, agent=claude_code.AGENT):
    tid = thread or store.current_thread(cwd)
    if not tid:
        raise SystemExit("no thread to link to (pass --thread)")
    session_id, transcript = session_args(cwd, session_id, transcript, agent=agent)
    other = store.find_session(session_id)
    if other and other != tid:
        raise SystemExit(f"session {session_id} already belongs to thread {other}")
    def attach(t):
        if any(s["session_id"] == session_id and s["agent"] != agent for s in t["sessions"]):
            raise SystemExit(f"session {session_id} is registered under another agent")
        store.add_session(t, agent, session_id, transcript)

    store.update(tid, attach)
    store.set_current(cwd, tid)
    return f"session {session_id} linked to thread {tid}"


link = link_session


def rebuild(tid):
    if not os.path.exists(store.thread_file(tid)):
        raise SystemExit(f"thread {tid} not found")
    with store.lock(tid, timeout=store.config()["lock_timeout"]):
        nodes = render(tid)
        return f"thread {tid}: {len(nodes)} nodes rendered from {len(events(tid))} deltas"
