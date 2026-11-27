"""Claude Code adapter: locate the session transcript and read it incrementally as normalized turns.

Render rule:
- main thread only (sidechain entries skipped; subagent output arrives as the Agent tool result);
- kept: user text (system-reminder blocks stripped), slash commands as `/name args`, assistant text,
  each tool call as `name(short args)`, each tool result truncated;
- dropped: thinking, meta entries, bookkeeping records, compaction summaries (the native summary is
  exactly what super-compact replaces).
"""
import datetime, glob, json, os, re

AGENT = "claude-code"
RESULT_CHARS = 400
ARGS_CHARS = 200
REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
CMD_NAME = re.compile(r"<command-name>(.*?)</command-name>", re.S)
CMD_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)


def projects_root():
    return os.path.join(os.path.expanduser("~"), ".claude", "projects")


def project_key(cwd):
    return re.sub(r"[^A-Za-z0-9]", "-", os.path.abspath(cwd))


def local_ts(ts):
    """ISO timestamp (UTC in the transcript) -> local 'YYYY-MM-DDTHH:MM', like every other time in the store."""
    try:
        return datetime.datetime.fromisoformat(ts).astimezone().strftime("%Y-%m-%dT%H:%M")
    except (TypeError, ValueError):
        return (ts or "")[:16]


def candidates(cwd, window):
    """Transcripts of the project that may be "the current conversation": every one written within
    `window` seconds of the newest. List of (session_id, path, mtime), newest first."""
    files = glob.glob(os.path.join(projects_root(), project_key(cwd), "*.jsonl"))
    out = sorted(((os.path.splitext(os.path.basename(p))[0], p, os.path.getmtime(p)) for p in files),
                 key=lambda c: c[2], reverse=True)
    return [c for c in out if out[0][2] - c[2] <= window]


def transcript_for(cwd, session_id):
    p = os.path.join(projects_root(), project_key(cwd), session_id + ".jsonl")
    if os.path.exists(p):
        return p
    found = glob.glob(os.path.join(projects_root(), "*", session_id + ".jsonl"))
    return found[0] if found else None


def text_of(content):
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def short(s, n):
    s = s.replace("\r", "")
    return s if len(s) <= n else s[:n] + f" …[+{len(s) - n} chars]"


def tool_args(inp):
    if not isinstance(inp, dict):
        return short(str(inp), ARGS_CHARS)
    for key in ("command", "file_path", "pattern", "description", "prompt", "url", "query"):
        if key in inp:
            return short(f"{key}={inp[key]}", ARGS_CHARS)
    return short(json.dumps(inp, ensure_ascii=False), ARGS_CHARS)


def result_text(b):
    c = b.get("content")
    if isinstance(c, list):
        c = "\n".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text")
    return short(str(c or ""), RESULT_CHARS)


def user_text(c):
    t = REMINDER.sub("", text_of(c)).strip()
    if t.startswith("<command-"):
        m = CMD_NAME.search(t)
        if not m:
            return ""
        a = CMD_ARGS.search(t)
        return (m.group(1).strip() + (" " + a.group(1).strip() if a and a.group(1).strip() else "")).strip()
    if t.startswith("<local-command"):
        return ""
    return t


def entry_turns(e):
    """Turns (kind, text, extra) contributed by one transcript entry."""
    if e.get("isSidechain") or e.get("isMeta") or e.get("isCompactSummary"):
        return []
    msg = e.get("message") or {}
    out = []
    if e.get("type") == "user":
        c = msg.get("content")
        t = user_text(c)
        if t:
            out.append(("user", t, None))
        if isinstance(c, list):
            for b in c:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    out.append(("result", result_text(b), None))
    elif e.get("type") == "assistant":
        for b in msg.get("content") or []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text" and b.get("text", "").strip():
                out.append(("assistant", b["text"].strip(), None))
            elif b.get("type") == "tool_use":
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                extra = {"tool": b.get("name"), "file_path": inp.get("file_path") or inp.get("notebook_path")}
                out.append(("tool", f"{b.get('name')}({tool_args(b.get('input'))})", extra))
    return out


def read(path, offset, normalize=entry_turns):
    """Read complete lines from byte `offset`. Returns (turns, new_offset).

    A live transcript may end in a half-written line, so the offset only advances past the last
    newline. Each turn is a dict {ts, kind, text[, tool, file_path]} without an id (ids are
    thread-global and assigned by the caller).
    """
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read()
    end = data.rfind(b"\n")
    if end < 0:
        return [], offset
    turns = []
    for line in data[:end + 1].splitlines():
        try:
            e = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(e, dict):
            continue
        ts = local_ts(e.get("timestamp"))
        for kind, text, extra in normalize(e):
            t = {"ts": ts, "kind": kind, "text": text}
            if extra:
                t.update({k: v for k, v in extra.items() if v})
            turns.append(t)
    return turns, offset + end + 1
