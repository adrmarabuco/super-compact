"""Per-session status file for agent UIs: <home>/sessions/<session_id>.json.

The Python core computes the state; the agent's UI (the Claude Code status bar module) only reads
this file and draws it, so there is no logic in the UI and no process spawned per refresh. It is
rewritten whenever the state changes: after each ingest, at every build step, at compaction and when
a resume package is injected. Writing it never breaks the operation that triggered it.
"""
import os, time

from . import builder, graph, store


def path(session_id):
    return os.path.join(store.home(), "sessions", f"{session_id}.json")


def unsaved(t, turns):
    """What a compaction would still have to record: content (≈ tokens) and real messages."""
    pend = [x for x in turns if graph.tid_num(x) > t["built_upto"]]
    chars = len(graph.fmt_turns(pend)) if pend else 0
    return {"chars": chars, "tokens": round(chars / 4),
            "messages": sum(1 for x in pend if x["kind"] in ("user", "assistant"))}


def writer_for(cfg, agent, tid):
    """The model that writes for this agent, and whether the last run had to fall back."""
    w = builder.writer(builder.for_agent(cfg, agent))
    out = {"model": w["model"] or w["label"].split(" via ")[0], "cli": w["cli"], "fallback": None}
    recs = [r for r in store.read_jsonl(store.path(tid, "build-log.jsonl")) if r.get("agent") == agent and r.get("writer")]
    if w["model"] and recs and recs[-1]["writer"].startswith("active:"):
        out.update(model=recs[-1]["writer"][len("active:"):], fallback=w["model"])
    return out


def compute(tid, turns=None):
    """Status of the thread for each of its sessions: {session_id: dict}."""
    cfg = store.config()
    t = store.load(tid)
    ts = turns if turns is not None else store.read_jsonl(store.path(tid, "turns.jsonl"))
    u = unsaved(t, ts)
    nodes = 0
    gp = store.path(tid, "graph.jsonl")
    if os.path.exists(gp):
        with open(gp, encoding="utf-8") as f:
            nodes = sum(1 for line in f if line.strip())
    building = None
    pr = store.read_json(store.path(tid, "progress.json"))
    if pr and os.path.exists(store.path(tid, "lock")):  # no lock: the build that wrote it is gone
        building = {"step": pr.get("step"), "steps": pr.get("steps"), "eta_secs": pr.get("eta_secs", 0),
                    "started_epoch": pr.get("started_epoch"), "writer": pr.get("writer"),
                    "from_scratch": t["built_upto"] == 0}
    hp = store.read_json(store.path(tid, "handoff.pending"))
    injected = (t.get("last_injected") or {}).get("session")
    base = {"thread": tid, "updated_epoch": time.time(), "unsaved": u,
            "auto_save": cfg["auto_save"], "auto_save_chars": cfg["auto_save_chars"],
            "next_save": round(min(1.0, u["chars"] / cfg["auto_save_chars"]), 3) if cfg["auto_save_chars"] else None,
            "building": building, "nodes": nodes,
            "pending": {"degraded": bool(hp.get("degraded"))} if hp else None,
            "status_line": cfg["status_line"], "compact_warn": cfg["compact_warn"],
            "last_save": t.get("last_save")}
    return {s["session_id"]: dict(base, session=s["session_id"], agent=s["agent"],
                                  writer=writer_for(cfg, s["agent"], tid), resumed=injected == s["session_id"])
            for s in t["sessions"]}


def publish(tid, turns=None):
    try:
        for sid, data in compute(tid, turns).items():
            store.write_json(path(sid), data)
    except Exception as e:  # the status bar must never break a save or a compaction
        try:
            store.append_text(os.path.join(store.home(), "hook-errors.log"),
                              f"--- {store.now()} statusfile.publish({tid}): {e!r}\n")
        except OSError:
            pass


def publish_all():
    """Refresh the status file of every session that has one (after a settings change)."""
    root = os.path.join(store.home(), "sessions")
    have = {n[:-5] for n in os.listdir(root) if n.endswith(".json") and not n.endswith(".bar.json")} if os.path.isdir(root) else set()
    for tid in store.all_threads():
        if any(s["session_id"] in have for s in store.load(tid)["sessions"]):
            publish(tid)
