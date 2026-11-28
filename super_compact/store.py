"""On-disk store: ~/.super-compact (or $SUPER_COMPACT_HOME).

Layout (see DESIGN.md):
  config.json                       optional user config
  projects/<cwd hash>/current       id of the active thread for that project
  threads/<thread>/thread.json      sessions, read offsets, turn counter, build cursor
  threads/<thread>/turns.jsonl      every ingested turn (append-only, canonical)
  threads/<thread>/turns.md         same turns, rendered with T-ids (append-only; Grep target)
  threads/<thread>/deltas.jsonl     one event per build step (append-only; never rewritten)
  threads/<thread>/graph.jsonl, index.md, nodes/, state.md, tail.md   derived, rewritten atomically
  threads/<thread>/raw/             builder outputs kept before parsing
  threads/<thread>/handoff.pending  written by handoff, consumed by continue
"""
import contextlib, hashlib, json, os, time, uuid

DEFAULT_CONFIG = {
    "builder": None,             # custom command for every agent; None = each agent's own CLI (see builder.py)
    # The writer is a cheap model of the agent that triggers the save, never the main agent itself.
    # These are starting points, not a list of supported models: models change, so set your own with
    # `super-compact config claude_model <id>`; a model the CLI refuses falls back to the active one.
    "claude_model": "claude-haiku-5-5",
    "codex_model": "gpt-6-luna",
    "tail_chars": 15000,
    "degraded_tail_chars": 40000,
    "segment_chars": 120000,     # one builder call never sees more raw text than this
    "auto_save": True,           # the Stop hook saves in background after each turn (plugin setting auto_save)
    "auto_save_chars": 60000,    # ... and calls the builder only once this much is unsaved
    "save_min_chars": 20000,     # a manual save below this skips the builder unless --force (compact always builds)
    "builder_timeout": 600,
    "effort": None,              # builder `--effort` (low|medium|high|...); None = the CLI default
    "lock_timeout": 30,          # a handoff waits this long for a lock held by something else
    "compact_wait": 900,         # ... and up to this long while a save is visibly building
    "locate_window": 600,        # without --session, transcripts written this close to the newest are candidates
    "pending_max_age": 7200,     # SessionStart ignores a handoff older than this (seconds)
    "inject_chars": 9500,        # Claude Code caps hook-injected context at 10,000 characters
    # What the status bar shows, in order (like Codex's status_line): any of STATUS_ITEMS. States
    # (writing, up to date, ready for /clear, resumed) and the fallback warning always show.
    "status_line": ["model", "unsaved-tokens", "unsaved-messages", "next-save", "step", "eta"],
    "compact_warn": 85,          # context window use (percent) that shows "compact soon"; 0 = never
}

NO_WINDOW = {"creationflags": 0x08000000} if os.name == "nt" else {}  # CREATE_NO_WINDOW: no console pops up


def home():
    return os.path.abspath(os.environ.get("SUPER_COMPACT_HOME") or os.path.join(os.path.expanduser("~"), ".super-compact"))


PLUGIN_OPTIONS = {"auto_save": "auto_save", "model": "claude_model", "status_line": "status_line"}  # userConfig -> config
ALIASES = {"model": "claude_model"}  # older config files and commands
STATUS_ITEMS = ("model", "unsaved-tokens", "unsaved-messages", "next-save", "step", "eta")


def option_value(key, raw):
    if raw is None or raw.strip() == "" or raw.startswith("${"):  # unset or unsubstituted
        return None
    if isinstance(DEFAULT_CONFIG[key], bool):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(DEFAULT_CONFIG[key], list):  # a multi-select option: JSON array or a comma/space list
        try:
            v = json.loads(raw)
        except json.JSONDecodeError:
            v = raw.replace(",", " ").split()
        return [str(x) for x in v] if isinstance(v, list) else None
    return raw.strip()


def config():
    """Defaults < <home>/config.json < plugin settings (CLAUDE_PLUGIN_OPTION_<KEY>, set by Claude Code in hooks)."""
    cfg = dict(DEFAULT_CONFIG)
    p = os.path.join(home(), "config.json")
    if os.path.exists(p):
        saved = read_json(p)
        for old, new in ALIASES.items():
            if old in saved and new not in saved:
                saved[new] = saved[old]
            saved.pop(old, None)
        cfg.update(saved)
    for option, key in PLUGIN_OPTIONS.items():
        v = option_value(key, os.environ.get(f"CLAUDE_PLUGIN_OPTION_{option.upper()}"))
        if v is not None:
            cfg[key] = v
    return cfg


CHARS_MIN, CHARS_MAX = 5000, 500000
_BOOLS = {"on": True, "true": True, "yes": True, "1": True, "off": False, "false": False, "no": False, "0": False}


def _parse_bool(v):
    b = _BOOLS.get(str(v).strip().lower())
    if b is None:
        raise SystemExit(f"invalid value {v!r}: use on/off (also true/false, yes/no, 1/0)")
    return b


def _parse_chars(v):
    s = str(v).strip().lower().replace("_", "")
    mult = 1000 if s.endswith("k") else 1
    try:
        n = float(s[:-1] if mult == 1000 else s) * mult
    except ValueError:
        raise SystemExit(f"invalid value {v!r}: a number of characters, e.g. 60000, 60k or 7.5k") from None
    if n != n or n in (float("inf"), float("-inf")) or not CHARS_MIN <= n <= CHARS_MAX:
        raise SystemExit(f"invalid value {v!r}: the threshold must be between 5k and 500k characters")
    return int(round(n))


def _parse_percent(v):
    s = str(v).strip().lower().rstrip("%")
    if s in ("off", "0"):
        return 0
    try:
        n = int(s)
    except ValueError:
        raise SystemExit(f"invalid value {v!r}: a percent from 50 to 99, or off") from None
    if not 50 <= n <= 99:
        raise SystemExit(f"invalid value {v!r}: the percent must be between 50 and 99 (or off)")
    return n


def _parse_model(v):
    s = str(v).strip()
    if not s:
        raise SystemExit("invalid value: a model id cannot be empty (use --reset to go back to the default)")
    return s


def _parse_status_line(v):
    if isinstance(v, list):
        items = v
    else:
        s = str(v).strip()
        try:
            items = json.loads(s)
        except json.JSONDecodeError:
            items = s.replace(",", " ").split()
        if not isinstance(items, list):
            items = s.replace(",", " ").split()
    items = [str(x).strip() for x in items]
    bad = [x for x in items if x not in STATUS_ITEMS]
    if bad:
        raise SystemExit(f"unknown status item(s): {', '.join(bad)}; accepted: {', '.join(STATUS_ITEMS)}")
    dup = sorted({x for x in items if items.count(x) > 1})
    if dup:
        raise SystemExit(f"duplicate status item(s): {', '.join(dup)}; each item may appear once")
    return items


# The settings meant for users: key -> (parser, description, accepted values). Everything else in
# DEFAULT_CONFIG is advanced (JSON-parsed, not validated).
USER_SETTINGS = {
    "auto_save": (_parse_bool, "save in background after each turn", "on | off"),
    "auto_save_chars": (_parse_chars, "unsaved characters that trigger an automatic background save",
                        "5k to 500k characters (60000, 60k, 7.5k)"),
    "claude_model": (_parse_model, "writer model for Claude Code (alias: model)", "any model id claude -p accepts"),
    "codex_model": (_parse_model, "writer model for Codex", "any model id codex exec accepts"),
    "status_line": (_parse_status_line, "items shown in the status bar, in order",
                    "list of: " + ", ".join(STATUS_ITEMS) + " (may be empty)"),
    "compact_warn": (_parse_percent, "context window use that shows the compact soon warning",
                     "50 to 99 (percent) | off"),
}


def set_config(key, value):
    """Persist one key in <home>/config.json. User settings are validated; advanced keys are JSON-parsed."""
    key = ALIASES.get(key, key)
    if key not in DEFAULT_CONFIG:
        raise SystemExit(f"unknown config key {key!r}; known: {', '.join(DEFAULT_CONFIG)}")
    if key in USER_SETTINGS:
        value = USER_SETTINGS[key][0](value)
    else:
        try:
            value = json.loads(value)
        except (TypeError, json.JSONDecodeError):
            pass
    p = os.path.join(home(), "config.json")
    cfg = read_json(p, {})
    for old, new in ALIASES.items():
        if new == key:
            cfg.pop(old, None)
    cfg[key] = value
    write_json(p, cfg)
    return cfg


def reset_config(key):
    """Remove a key from <home>/config.json, so the default applies again."""
    key = ALIASES.get(key, key)
    if key not in DEFAULT_CONFIG:
        raise SystemExit(f"unknown config key {key!r}; known: {', '.join(DEFAULT_CONFIG)}")
    p = os.path.join(home(), "config.json")
    cfg = read_json(p, {})
    for k in [key] + [old for old, new in ALIASES.items() if new == key]:
        cfg.pop(k, None)
    write_json(p, cfg)
    return cfg


def source(key):
    """Where config()[key] comes from: 'plugin option', 'config.json' or 'default'."""
    key = ALIASES.get(key, key)
    for option, k in PLUGIN_OPTIONS.items():
        if k == key and option_value(k, os.environ.get(f"CLAUDE_PLUGIN_OPTION_{option.upper()}")) is not None:
            return "plugin option"
    saved = read_json(os.path.join(home(), "config.json"), {})
    if key in saved or any(old in saved for old, new in ALIASES.items() if new == key):
        return "config.json"
    return "default"


def user_settings():
    """The user-facing settings as a list of dicts (key, value, source, description, accepted)."""
    cfg = config()
    return [{"key": k, "value": cfg[k], "source": source(k), "description": d, "accepted": a}
            for k, (_, d, a) in USER_SETTINGS.items()]


def read_json(p, default=None):
    if not os.path.exists(p):
        return default
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def write_atomic(p, text):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = f"{p}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, p)


def write_json(p, obj):
    write_atomic(p, json.dumps(obj, indent=2, ensure_ascii=False) + "\n")


def append_jsonl(p, records):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "a", encoding="utf-8", newline="\n") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def read_jsonl(p):
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def append_text(p, text):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "a", encoding="utf-8", newline="\n") as f:
        f.write(text)


def norm_cwd(cwd):
    return os.path.normcase(os.path.abspath(cwd))


def project_dir(cwd):
    return os.path.join(home(), "projects", hashlib.sha256(norm_cwd(cwd).encode()).hexdigest()[:16])


def current_thread(cwd):
    p = os.path.join(project_dir(cwd), "current")
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            tid = f.read().strip()
        if tid and os.path.exists(thread_file(tid)):
            return tid
    return None


def set_current(cwd, tid):
    pd = project_dir(cwd)
    write_atomic(os.path.join(pd, "current"), tid + "\n")
    write_atomic(os.path.join(pd, "cwd.txt"), os.path.abspath(cwd) + "\n")


def thread_dir(tid):
    return os.path.join(home(), "threads", tid)


def thread_file(tid):
    return os.path.join(thread_dir(tid), "thread.json")


def path(tid, *parts):
    return os.path.join(thread_dir(tid), *parts)


def new_thread(cwd):
    tid = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    t = {"id": tid, "cwd": os.path.abspath(cwd), "created": now(), "language": None,
         "sessions": [], "next_turn": 1, "built_upto": 0, "seq": 0}
    write_json(thread_file(tid), t)
    set_current(cwd, tid)
    return t


def load(tid):
    return read_json(thread_file(tid))


def save(t):
    write_json(thread_file(t["id"]), t)


def update(tid, fn):
    """Read-modify-write of thread.json under a short meta lock, always on the fresh copy.

    Every writer goes through here and touches only its own fields, so a long background build
    can never write back a stale copy (e.g. drop a session that `continue` linked meanwhile)."""
    with lock(tid, timeout=10, name="meta.lock", stale=60):
        t = load(tid)
        fn(t)
        save(t)
        return t


def all_threads():
    root = os.path.join(home(), "threads")
    if not os.path.isdir(root):
        return []
    return sorted(d for d in os.listdir(root) if os.path.exists(thread_file(d)))


def find_session(session_id):
    for tid in all_threads():
        if any(s["session_id"] == session_id for s in load(tid)["sessions"]):
            return tid
    return None


def add_session(t, agent, session_id, transcript_path):
    for s in t["sessions"]:
        if s["session_id"] == session_id:
            if transcript_path and s.get("transcript_path") != transcript_path:
                s["transcript_path"] = transcript_path
            return s
    s = {"agent": agent, "session_id": session_id, "transcript_path": transcript_path,
         "offset": 0, "linked": now()}
    t["sessions"].append(s)
    return s


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


class LockTimeout(Exception):
    pass


@contextlib.contextmanager
def lock(tid, timeout, stale=1800, name="lock"):
    """Exclusive per-thread lock (a background checkpoint and a handoff may race)."""
    p = path(tid, name)
    deadline = time.time() + timeout
    while True:
        try:
            fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {now()}".encode())
            os.close(fd)
            break
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(p) > stale:
                    os.remove(p)
                    continue
            except FileNotFoundError:
                continue
            if time.time() >= deadline:
                raise LockTimeout(p)
            time.sleep(0.2)
    try:
        yield
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.remove(p)
