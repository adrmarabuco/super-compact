"""Graph: apply append-only deltas, validate builder output, render index/nodes (no LLM here)."""
import re

TYPES = {"goal": "G", "decision": "D", "task": "T", "dead_end": "X", "open_question": "Q"}
STATUSES = ("open", "done", "superseded")
LABEL = {"user": "USER", "assistant": "ASSISTANT", "tool": "TOOL CALL", "result": "TOOL RESULT"}


def apply_deltas(events):
    nodes, order = {}, []
    for ev in events:
        for n in ev.get("nodes", []):
            if n["id"] not in nodes:
                order.append(n["id"])
            nodes[n["id"]] = dict(n)
        for s in ev.get("status_updates", []):
            if s.get("id") in nodes:
                nodes[s["id"]]["status"] = s["status"]
                nodes[s["id"]].setdefault("closed", []).append({k: s.get(k) for k in ("time", "refs", "reason") if s.get(k)})
    return [nodes[i] for i in order]


def _as_list(v):
    if v is None or v == "":
        return []
    return v if isinstance(v, list) else [v]


def validate(delta, existing):
    """Normalize a builder delta against the current graph. Returns (delta, warnings).

    - fills missing fields, coerces enums;
    - renumbers new ids that collide with existing ones (or with each other) and remaps references
      to them inside this delta (the builder meant its own new node);
    - drops status updates for unknown ids or invalid statuses.
    """
    warnings = []
    known = {n["id"] for n in existing}
    used = set(known)
    nums = {}
    for i in used:
        m = re.match(r"([A-Z]+)(\d+)$", i)
        if m:
            nums[m.group(1)] = max(nums.get(m.group(1), 0), int(m.group(2)))
    remap, out_nodes = {}, []
    for raw in delta.get("nodes") or []:
        if not isinstance(raw, dict):
            warnings.append(f"node is not an object: {raw!r}"[:200])
            continue
        n = dict(raw)
        typ = n.get("type") if n.get("type") in TYPES else "task"
        if typ != n.get("type"):
            warnings.append(f"node {n.get('id')}: unknown type {n.get('type')!r} -> task")
        n["type"] = typ
        old = str(n.get("id") or "")
        if not old or old in used:
            p = TYPES[typ]
            nums[p] = nums.get(p, 0) + 1
            new = f"{p}{nums[p]}"
            while new in used:
                nums[p] += 1
                new = f"{p}{nums[p]}"
            if old:
                remap[old] = new
                warnings.append(f"id {old} already used -> {new}")
            n["id"] = new
        else:
            m = re.match(r"([A-Z]+)(\d+)$", old)
            if m:
                nums[m.group(1)] = max(nums.get(m.group(1), 0), int(m.group(2)))
        used.add(n["id"])
        n["title"] = str(n.get("title") or "").strip() or "(untitled)"
        n["summary"] = str(n.get("summary") or "").strip()
        n["status"] = n.get("status") if n.get("status") in STATUSES else "open"
        n["parent"] = str(n.get("parent") or "")
        n["rejected"] = [r for r in _as_list(n.get("rejected")) if isinstance(r, dict)]
        for k in ("supersedes", "relates", "refs"):
            n[k] = [str(x) for x in _as_list(n.get(k))]
        n["time"] = str(n.get("time") or "")
        out_nodes.append(n)
    for n in out_nodes:
        if n["parent"] in remap:
            n["parent"] = remap[n["parent"]]
        n["supersedes"] = [remap.get(x, x) for x in n["supersedes"]]
        n["relates"] = [remap.get(x, x) for x in n["relates"]]
    new_ids = {n["id"] for n in out_nodes}
    ups = []
    for s in delta.get("status_updates") or []:
        if not isinstance(s, dict) or s.get("id") not in known | new_ids:
            warnings.append(f"status update for unknown id dropped: {s!r}"[:200])
            continue
        if s.get("status") not in STATUSES:
            warnings.append(f"status update with invalid status dropped: {s!r}"[:200])
            continue
        ups.append({k: s[k] for k in ("id", "status", "time", "refs", "reason") if k in s})
    # a node that supersedes another implies the old one is superseded
    flagged = {u["id"] for u in ups if u["status"] == "superseded"}
    for n in out_nodes:
        for old in n["supersedes"]:
            if old in known and old not in flagged:
                ups.append({"id": old, "status": "superseded", "time": n["time"], "refs": n["refs"]})
                flagged.add(old)
    return {"nodes": out_nodes, "status_updates": ups}, warnings


def node_md(n, level=3):
    meta = [n["type"], n["status"], n.get("time", "")]
    out = [f"{'#' * level} {n['id']} — {n['title']} [{' · '.join(x for x in meta if x)}]"]
    if n.get("summary"):
        out.append(n["summary"])
    for r in n.get("rejected") or []:
        out.append(f"- Rejected: {r.get('option')} — {r.get('reason')}")
    if n.get("parent"):
        out.append(f"- Parent: {n['parent']}")
    if n.get("supersedes"):
        out.append(f"- Supersedes: {', '.join(n['supersedes'])}")
    if n.get("relates"):
        out.append(f"- Relates: {', '.join(n['relates'])}")
    for c in n.get("closed") or []:
        bits = [c.get("time") or "", ", ".join(c.get("refs") or []), c.get("reason") or ""]
        out.append(f"- Status change: {' · '.join(b for b in bits if b)}")
    out.append(f"- Refs: {', '.join(n.get('refs') or [])}")
    return "\n".join(out) + "\n"


def index_md(nodes):
    """One line per node, indented under its parent (children follow their parent)."""
    kids, ids = {}, {n["id"] for n in nodes}
    for n in nodes:
        kids.setdefault(n["parent"] if n.get("parent") in ids else "", []).append(n)
    lines, seen = [], set()

    def walk(n, depth):
        if n["id"] in seen:
            return
        seen.add(n["id"])
        lines.append(f"{'  ' * depth}- {n['id']} [{n['type']} · {n['status']}] {n['title']}")
        for c in kids.get(n["id"], []):
            walk(c, depth + 1)
    for r in kids.get("", []):
        walk(r, 0)
    for n in nodes:  # parent cycles
        walk(n, 0)
    return "\n".join(lines)


def fmt_turns(turns):
    out = []
    for t in turns:
        if t["kind"] in ("tool", "result"):
            out.append(f"[{t['id']} {t['ts']}] {LABEL[t['kind']]}: {t['text']}")
        else:
            out.append(f"\n### [{t['id']} {t['ts']}] {LABEL[t['kind']]}\n{t['text']}\n")
    return "\n".join(out) + "\n"


def tid_num(t):
    return int(t["id"][1:])
