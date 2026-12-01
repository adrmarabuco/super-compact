"""super-compact command line."""
import argparse, json, os, sys

from . import claude_code, ops


def hook(event):
    """Never break the agent's session: errors go to <home>/hook-errors.log and the exit code is 0."""
    import json, traceback
    from . import store
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8") or "{}")
        if event == "session-start":
            pack = ops.session_start(payload)
            if pack:
                print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": pack}},
                                 ensure_ascii=False))
        elif event == "stop":
            ops.stop(payload)
    except BaseException:
        try:
            store.append_text(os.path.join(store.home(), "hook-errors.log"), f"--- {store.now()} {event}\n{traceback.format_exc()}")
        except OSError:
            pass
    return 0


def main(argv=None):
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="super-compact", description="Incremental context graph that replaces native compaction.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def agent_opt(p):
        p.add_argument("--agent", choices=ops.ADAPTERS, default=claude_code.AGENT,
                       help="transcript adapter (Codex uses CODEX_THREAD_ID when --session is omitted)")

    def common(p, session=True):
        p.add_argument("--cwd", default=os.getcwd(), help="project directory (default: current)")
        p.add_argument("--thread", help="thread id (default: the project's current thread)")
        if session:
            agent_opt(p)
            p.add_argument("--session", help="agent session id (default: newest transcript of the project)")
            p.add_argument("--transcript", help="path of the session transcript")

    def builder_opts(p):
        p.add_argument("--quiet", action="store_true", help="no progress lines")
        p.add_argument("--model", help="builder model for this run (the plugin skills pass the plugin setting)")

    p = sub.add_parser("compact", help="replaces /compact: final save + state block + last turns; then run /clear")
    common(p)
    p.add_argument("--timeout", type=int, help="seconds per builder call before falling back to degraded mode")
    builder_opts(p)

    p = sub.add_parser("save", help="record the conversation in the graph now (also automatic after each turn)")
    common(p)
    p.add_argument("--force", action="store_true", help="build even below save_min_chars")
    p.add_argument("--background", action="store_true", help="run detached and return at once")
    p.add_argument("--auto", action="store_true", help="build only past auto_save_chars (used by the Stop hook)")
    builder_opts(p)

    p = sub.add_parser("resume", aliases=["continue"], help="print (or write) the resume package left by compact")
    common(p)
    p.add_argument("--format", choices=["prompt", "file"], default="prompt")
    p.add_argument("--max-chars", type=int, help="above this size, print only intro + state and point to a file")
    p.add_argument("--no-link", action="store_true", help="do not link the calling session to the thread")

    p = sub.add_parser("status", help="active thread, what is saved, running save, pending compaction")
    common(p, session=False)
    p.add_argument("--session", help="with --json: the status the status bar reads for this session")
    p.add_argument("--json", action="store_true", help="print the per-session status file (and refresh it)")

    p = sub.add_parser("show", help="print one node")
    common(p, session=False)
    p.add_argument("node")

    p = sub.add_parser("threads", help="list threads")
    common(p, session=False)
    p.add_argument("--format", choices=["plain", "picker"], default="plain")
    p.add_argument("--project-only", action="store_true", help="only list threads for this project")

    p = sub.add_parser("link", help="link an existing session to a thread")
    common(p, session=False)
    p.add_argument("session")
    p.add_argument("--transcript")
    agent_opt(p)

    p = sub.add_parser("config", help="show the configuration, or set one key (e.g. config model claude-sonnet-5-5)")
    p.add_argument("key", nargs="?")
    p.add_argument("value", nargs="?")
    p.add_argument("--reset", action="store_true", help="remove the key from config.json (back to the default)")
    p.add_argument("--json", action="store_true", help="machine-readable dump of the user-facing settings")

    p = sub.add_parser("hook", help="entry point for agent hooks (reads the hook JSON on stdin)")
    p.add_argument("event", choices=["session-start", "stop"])

    p = sub.add_parser("rebuild", help="re-render graph/index/nodes from deltas.jsonl (no LLM)")
    common(p, session=False)

    a = ap.parse_args(argv)
    if getattr(a, "model", None) and not a.model.startswith("${"):  # unsubstituted plugin placeholder
        os.environ["SUPER_COMPACT_MODEL"] = a.model
    if a.cmd == "hook":
        return hook(a.event)
    if a.cmd == "config":
        from . import builder, statusfile, store
        if a.reset:
            if not a.key or a.value is not None:
                raise SystemExit("usage: config --reset <key>")
            store.reset_config(a.key)
            statusfile.publish_all()  # the status bar reads the settings from the status files
        elif a.key and a.value is not None:
            store.set_config(a.key, a.value)
            statusfile.publish_all()
        cfg = store.config()
        if a.json:
            print(json.dumps(store.user_settings(), ensure_ascii=False, indent=2))
        elif a.key:
            key = store.ALIASES.get(a.key, a.key)
            if key not in cfg:
                raise SystemExit(f"unknown config key {a.key!r}; known: {', '.join(store.DEFAULT_CONFIG)}")
            print(json.dumps(cfg[key], ensure_ascii=False))
        else:
            print("settings (change with: config <key> <value>; undo with: config --reset <key>)")
            for s in store.user_settings():
                print(f"{s['key']:16} {json.dumps(s['value'], ensure_ascii=False)}   [{s['source']}]")
                print(f"{'':16} {s['description']}; accepted: {s['accepted']}")
            print("\nadvanced")
            for k, v in cfg.items():
                if k not in store.USER_SETTINGS:
                    print(f"{k:22} {json.dumps(v, ensure_ascii=False)}")
            for agent in builder.AGENT_CLI:
                c = builder.for_agent(cfg, agent)
                argv = builder.command(c, builder.writer(c)["model"], "-")
                print(f"{'(builder: ' + agent + ')':22} {' '.join(x or chr(34) * 2 for x in argv)}")
        return 0
    if a.cmd == "save":
        print(ops.checkpoint(a.cwd, a.session, a.transcript, a.force, a.background, a.auto,
                             None if a.quiet else sys.stdout, agent=a.agent))
    elif a.cmd == "compact":
        t, degraded = ops.handoff(a.cwd, a.session, a.transcript, a.timeout, None if a.quiet else sys.stdout,
                                  agent=a.agent)
        next_step = "run /clear" if a.agent == claude_code.AGENT else "run resume --agent codex in the next session"
        print(f"compaction saved for thread {t['id']}; {next_step} to continue from it"
              + (f" (degraded: {degraded})" if degraded else ""))
    elif a.cmd in ("resume", "continue"):
        print(ops.cont(a.cwd, a.thread, a.session, a.transcript, a.format, a.max_chars, not a.no_link, agent=a.agent))
    elif a.cmd == "status" and a.json:
        from . import statusfile, store
        tid = a.thread or (store.find_session(a.session) if a.session else None) or store.current_thread(a.cwd)
        if not tid:
            raise SystemExit("no thread for this session or project")
        data = statusfile.compute(tid)
        statusfile.publish(tid)
        print(json.dumps(data.get(a.session) if a.session else data, ensure_ascii=False, indent=2))
    elif a.cmd == "status":
        print(ops.status(a.cwd, a.thread))
    elif a.cmd == "show":
        print(ops.show(a.cwd, a.node, a.thread))
    elif a.cmd == "threads":
        print(ops.threads(a.cwd, project_only=a.project_only, picker=a.format == "picker"))
    elif a.cmd == "link":
        print(ops.link(a.cwd, a.session, a.transcript, a.thread, agent=a.agent))
    elif a.cmd == "rebuild":
        from . import store
        tid = a.thread or store.current_thread(a.cwd)
        if not tid:
            raise SystemExit("no thread (pass --thread)")
        print(ops.rebuild(tid))
    return 0
