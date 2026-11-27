"""super-compact command line."""
import argparse, os, sys

from . import ops


def main(argv=None):
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="super-compact", description="Incremental context graph that replaces native compaction.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, session=True):
        p.add_argument("--cwd", default=os.getcwd(), help="project directory (default: current)")
        p.add_argument("--thread", help="thread id (default: the project's current thread)")
        if session:
            p.add_argument("--session", help="agent session id (default: newest transcript of the project)")
            p.add_argument("--transcript", help="path of the session transcript")

    p = sub.add_parser("checkpoint", help="ingest new turns and build a delta")
    common(p)
    p.add_argument("--force", action="store_true", help="build even below checkpoint_min_chars")
    p.add_argument("--background", action="store_true", help="run detached and return at once")

    p = sub.add_parser("handoff", help="final checkpoint + state.md + tail.md + handoff.pending")
    common(p)
    p.add_argument("--timeout", type=int, help="seconds per builder call before falling back to degraded mode")

    p = sub.add_parser("continue", help="print (or write) the resume package")
    common(p)
    p.add_argument("--format", choices=["prompt", "file"], default="prompt")
    p.add_argument("--max-chars", type=int, help="above this size, print only intro + state and point to a file")
    p.add_argument("--no-link", action="store_true", help="do not link the calling session to the thread")

    p = sub.add_parser("status", help="active thread, read progress, pending handoff")
    common(p, session=False)

    p = sub.add_parser("show", help="print one node")
    common(p, session=False)
    p.add_argument("node")

    p = sub.add_parser("threads", help="list threads")
    common(p, session=False)

    p = sub.add_parser("link", help="link an existing session to a thread")
    common(p, session=False)
    p.add_argument("session")
    p.add_argument("--transcript")

    p = sub.add_parser("rebuild", help="re-render graph/index/nodes from deltas.jsonl (no LLM)")
    common(p, session=False)

    a = ap.parse_args(argv)
    if a.cmd == "checkpoint":
        print(ops.checkpoint(a.cwd, a.session, a.transcript, a.force, a.background))
    elif a.cmd == "handoff":
        t, degraded = ops.handoff(a.cwd, a.session, a.transcript, a.timeout)
        print(f"handoff written for thread {t['id']}" + (f" (degraded: {degraded})" if degraded else ""))
    elif a.cmd == "continue":
        print(ops.cont(a.cwd, a.thread, a.session, a.transcript, a.format, a.max_chars, not a.no_link))
    elif a.cmd == "status":
        print(ops.status(a.cwd, a.thread))
    elif a.cmd == "show":
        print(ops.show(a.cwd, a.node, a.thread))
    elif a.cmd == "threads":
        print(ops.threads(a.cwd))
    elif a.cmd == "link":
        print(ops.link(a.cwd, a.session, a.transcript, a.thread))
    elif a.cmd == "rebuild":
        from . import store
        tid = a.thread or store.current_thread(a.cwd)
        if not tid:
            raise SystemExit("no thread (pass --thread)")
        print(ops.rebuild(tid))
    return 0
