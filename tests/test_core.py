import json, os, shutil, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from super_compact import claude_code, graph, ops, store  # noqa: E402

FAKE = json.dumps([sys.executable, os.path.join(ROOT, "tests", "fake_builder.py")])


def read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


def entry(kind, content, ts="2026-11-27T10:00:00.000Z", **kw):
    return {"type": kind, "timestamp": ts, "isSidechain": False, "message": {"role": kind, "content": content}, **kw}


def user(text, **kw):
    return entry("user", text, **kw)


def assistant(blocks, **kw):
    return entry("assistant", blocks, **kw)


def write_lines(path, entries, mode="a"):
    with open(path, mode, encoding="utf-8", newline="\n") as f:
        for e in entries:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sc-test-")
        self.env = {k: os.environ.get(k) for k in ("SUPER_COMPACT_HOME", "SUPER_COMPACT_BUILDER", "FAKE_BUILDER_MODE", "FAKE_BUILDER_LOG")}
        os.environ["SUPER_COMPACT_HOME"] = os.path.join(self.tmp, "home")
        os.environ["SUPER_COMPACT_BUILDER"] = FAKE
        os.environ.pop("FAKE_BUILDER_MODE", None)
        self.cwd = os.path.join(self.tmp, "proj")
        os.makedirs(self.cwd)
        self.tr = os.path.join(self.tmp, "s1.jsonl")
        store.write_json(os.path.join(store.home(), "config.json"), {"checkpoint_min_chars": 0, "tail_chars": 2000})

    def tearDown(self):
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def session(self, n=3, path=None):
        path = path or self.tr
        es = []
        for i in range(n):
            es += [user(f"pedido {i} <system-reminder>lixo</system-reminder>"),
                   assistant([{"type": "thinking", "thinking": "x"}, {"type": "text", "text": f"resposta {i}"},
                              {"type": "tool_use", "name": "Edit", "input": {"file_path": f"src/f{i}.py", "old_string": "a"}}]),
                   user([{"type": "tool_result", "content": "ok " * 300}])]
        write_lines(path, es)


class ReaderTest(Base):
    def test_render_rules(self):
        write_lines(self.tr, [
            user("<command-message>init</command-message>\n<command-name>/init</command-name>\n<command-args>x y</command-args>"),
            user("expanded command body", isMeta=True),
            user("sub", isSidechain=True),
            user("resumo nativo", isCompactSummary=True),
            {"type": "attachment", "attachment": {}},
            user("olá <system-reminder>r</system-reminder>"),
            assistant([{"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]),
            user([{"type": "tool_result", "content": [{"type": "text", "text": "z" * 1000}]}]),
        ])
        turns, off = claude_code.read(self.tr, 0)
        self.assertEqual([(t["kind"], t["text"][:10]) for t in turns],
                         [("user", "/init x y"), ("user", "olá"), ("tool", "Bash(comma"), ("result", "zzzzzzzzzz")])
        self.assertIn("[+600 chars]", turns[3]["text"])
        self.assertEqual(off, os.path.getsize(self.tr))

    def test_partial_last_line_is_not_consumed(self):
        write_lines(self.tr, [user("um")])
        with open(self.tr, "a", encoding="utf-8") as f:
            f.write('{"type": "user", "message": {"content": "do')
        turns, off = claude_code.read(self.tr, 0)
        self.assertEqual(len(turns), 1)
        with open(self.tr, "a", encoding="utf-8") as f:
            f.write('is"}}\n')
        turns2, off2 = claude_code.read(self.tr, off)
        self.assertEqual([t["text"] for t in turns2], ["dois"])
        self.assertEqual(off2, os.path.getsize(self.tr))

    def test_project_key(self):
        self.assertEqual(claude_code.project_key(r"C:\Users\dev\Apps\my-project"), "C--Users-dev-Apps-my-project")


class GraphTest(unittest.TestCase):
    def test_validate_renumbers_and_remaps(self):
        existing = [{"id": "G1", "type": "goal", "status": "open", "title": "g", "parent": ""}]
        delta = {"nodes": [{"id": "G1", "type": "goal", "title": "nova"},
                           {"id": "D1", "type": "decision", "parent": "G1", "supersedes": ["G1"]},
                           {"id": "D1", "type": "weird"}],
                 "status_updates": [{"id": "nope", "status": "done"}, {"id": "G1", "status": "maybe"}]}
        d, warn = graph.validate(delta, existing)
        self.assertEqual([n["id"] for n in d["nodes"]], ["G2", "D1", "T1"])
        self.assertEqual(d["nodes"][1]["parent"], "G2")
        self.assertEqual(d["nodes"][2]["type"], "task")
        self.assertEqual(len(warn), 5)

    def test_supersedes_implies_status_update(self):
        existing = [{"id": "D1", "type": "decision", "status": "open", "title": "d", "parent": ""}]
        d, _ = graph.validate({"nodes": [{"id": "D2", "type": "decision", "supersedes": ["D1"]}]}, existing)
        self.assertEqual(d["status_updates"], [{"id": "D1", "status": "superseded", "time": "", "refs": []}])

    def test_index_hierarchy(self):
        nodes = graph.apply_deltas([{"nodes": [
            {"id": "T1", "type": "task", "status": "open", "title": "filho", "parent": "G1"},
            {"id": "G1", "type": "goal", "status": "open", "title": "raiz", "parent": ""}],
            "status_updates": [{"id": "T1", "status": "done"}]}])
        self.assertEqual(graph.index_md(nodes), "- G1 [goal · open] raiz\n  - T1 [task · done] filho")


class FlowTest(Base):
    def test_checkpoint_handoff_continue(self):
        self.session(3)
        msg = ops.checkpoint(self.cwd, "s1", self.tr)
        t = store.load(store.current_thread(self.cwd))
        self.assertIn("built up to T0012", msg)
        self.assertEqual(t["language"], "Portuguese")
        self.assertTrue(os.path.exists(store.path(t["id"], "raw", "delta-0001.txt")))
        self.assertIn("### [T0001", read(store.path(t["id"], "turns.md")))

        # nothing new -> no builder call
        self.assertIn("nothing new", ops.checkpoint(self.cwd, "s1", self.tr))

        self.session(2)
        t, degraded = ops.handoff(self.cwd, "s1", self.tr)
        self.assertIsNone(degraded)
        ev = store.read_jsonl(store.path(t["id"], "deltas.jsonl"))
        self.assertEqual([e["turns"] for e in ev], [["T0001", "T0012"], ["T0013", "T0020"]])
        self.assertEqual([n["id"] for n in ev[1]["nodes"]], ["G2", "T2"])  # renumbered
        self.assertEqual(ev[1]["nodes"][1]["parent"], "G2")
        state = read(store.path(t["id"], "state.md"))
        self.assertIn("Implementar o núcleo", state)
        self.assertIn("> pedido 1", state)  # last user request, verbatim
        self.assertLess(state.index("src/f0.py"), state.index("src/f1.py"))  # most recent edit last
        self.assertTrue(os.path.exists(store.path(t["id"], "handoff.pending")))

        # successor session picks the package up
        tr2 = os.path.join(self.tmp, "s2.jsonl")
        write_lines(tr2, [user("continue")])
        pack = ops.cont(self.cwd, session_id="s2", transcript=tr2)
        for part in ("resume package", "## State at handoff", "## Index", "- G1 [goal", "## Last turns", tr2):
            self.assertIn(part, pack)
        self.assertFalse(os.path.exists(store.path(t["id"], "handoff.pending")))
        t = store.load(t["id"])
        self.assertEqual([s["session_id"] for s in t["sessions"]], ["s1", "s2"])

        # turn ids keep counting across sessions
        ops.checkpoint(self.cwd, "s2", tr2)
        last = ops.turns(t["id"])[-1]
        self.assertEqual((last["id"], last["session"], last["text"]), ("T0021", "s2", "continue"))

    def test_new_session_without_handoff_gets_new_thread(self):
        self.session(1)
        ops.checkpoint(self.cwd, "s1", self.tr)
        first = store.current_thread(self.cwd)
        tr2 = os.path.join(self.tmp, "s2.jsonl")
        self.session(1, tr2)
        ops.checkpoint(self.cwd, "s2", tr2)
        self.assertNotEqual(store.current_thread(self.cwd), first)
        self.assertEqual(len(store.all_threads()), 2)

    def test_degraded_handoff_when_builder_fails(self):
        self.session(3)
        os.environ["FAKE_BUILDER_MODE"] = "fail"
        t, degraded = ops.handoff(self.cwd, "s1", self.tr)
        self.assertIn("builder failed", degraded)
        self.assertEqual(t["built_upto"], 0)
        self.assertIn("Degraded handoff", read(store.path(t["id"], "state.md")))
        self.assertIn("T0012", read(store.path(t["id"], "tail.md")))
        os.environ["FAKE_BUILDER_MODE"] = "ok"
        self.assertIn("built up to T0012", ops.checkpoint(self.cwd, "s1", self.tr))  # turns kept, built later

    def test_repair_call_and_claude_json(self):
        self.session(1)
        os.environ["FAKE_BUILDER_MODE"] = "bad-json"
        ops.checkpoint(self.cwd, "s1", self.tr)
        tid = store.current_thread(self.cwd)
        self.assertTrue(os.path.exists(store.path(tid, "raw", "delta-0001-repair.txt")))
        self.assertEqual(graph.apply_deltas(ops.events(tid))[0]["title"], "Reparado")
        os.environ["FAKE_BUILDER_MODE"] = "claude-json"
        self.session(1)
        ops.checkpoint(self.cwd, "s1", self.tr)
        log = store.read_jsonl(store.path(tid, "build-log.jsonl"))
        self.assertEqual(log[-1]["cost"], 0.01)

    def test_state_only_handoff_and_chunking(self):
        store.write_json(os.path.join(store.home(), "config.json"), {"checkpoint_min_chars": 0, "segment_chars": 1500})
        self.session(4)
        ops.checkpoint(self.cwd, "s1", self.tr)
        tid = store.current_thread(self.cwd)
        self.assertGreater(len(ops.events(tid)), 1)  # split into several builder calls
        t, degraded = ops.handoff(self.cwd, "s1", self.tr)  # nothing unbuilt -> state-only call
        self.assertIn("Tarefa do estado", read(store.path(tid, "state.md")))

    def test_continue_file_format_and_max_chars(self):
        self.session(2)
        ops.handoff(self.cwd, "s1", self.tr)
        out = ops.cont(self.cwd, max_chars=100, link=False)
        tid = store.current_thread(self.cwd)
        self.assertIn("Read this first", out)
        self.assertIn("## Index", read(store.path(tid, "continue.md")))

    def test_rebuild_is_deterministic(self):
        self.session(2)
        ops.checkpoint(self.cwd, "s1", self.tr)
        tid = store.current_thread(self.cwd)
        before = read(store.path(tid, "index.md"))
        os.remove(store.path(tid, "index.md"))
        shutil.rmtree(store.path(tid, "nodes"))
        ops.rebuild(tid)
        self.assertEqual(read(store.path(tid, "index.md")), before)
        self.assertIn("G1 — Objetivo", ops.show(self.cwd, "G1"))

    def test_lock_blocks_concurrent_checkpoint(self):
        self.session(1)
        ops.checkpoint(self.cwd, "s1", self.tr)
        tid = store.current_thread(self.cwd)
        with store.lock(tid, timeout=1):
            self.assertIn("another checkpoint", ops.checkpoint(self.cwd, "s1", self.tr))

    def test_stale_copy_does_not_drop_a_linked_session(self):
        self.session(1)
        ops.checkpoint(self.cwd, "s1", self.tr)
        tid = store.current_thread(self.cwd)
        stale = store.load(tid)  # what a long background build holds in memory
        ops.link(self.cwd, "s2", os.path.join(self.tmp, "s2.jsonl"))
        self.session(1)
        t, n = ops.ingest(stale)
        self.assertEqual(n, 4)
        self.assertEqual([s["session_id"] for s in t["sessions"]], ["s1", "s2"])
        self.assertEqual([s["session_id"] for s in store.load(tid)["sessions"]], ["s1", "s2"])

    def test_handoff_request_is_not_the_last_user_request(self):
        self.session(1)
        write_lines(self.tr, [
            user("rode o super-compact handoff"),
            assistant([{"type": "tool_use", "name": "Bash", "input": {"command": "python C:/x/super-compact.py handoff"}}]),
            user("/super-compact:handoff"),
        ])
        t, _ = ops.handoff(self.cwd, "s1", self.tr)
        state = read(store.path(t["id"], "state.md"))
        self.assertIn("> pedido 0", state)
        self.assertNotIn("rode o super-compact", state)

    def test_builder_env_guard(self):
        os.environ["SUPER_COMPACT_BUILDER_RUNNING"] = "1"
        try:
            self.assertIn("skipped", ops.checkpoint(self.cwd, "s1", self.tr))
        finally:
            del os.environ["SUPER_COMPACT_BUILDER_RUNNING"]


class LocateTest(Base):
    """Without --session the CLI must never guess between two live conversations of the project."""

    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp, "claude-projects")
        self.pdir = os.path.join(self.root, claude_code.project_key(self.cwd))
        os.makedirs(self.pdir)
        self.orig = claude_code.projects_root
        claude_code.projects_root = lambda: self.root

    def tearDown(self):
        claude_code.projects_root = self.orig
        super().tearDown()

    def conv(self, sid, age=0):
        p = os.path.join(self.pdir, sid + ".jsonl")
        self.session(1, p)
        t = os.path.getmtime(p) - age
        os.utime(p, (t, t))
        return p

    def test_single_conversation_is_guessed(self):
        self.conv("aaa")
        self.conv("old", age=3600)  # long idle: not a candidate
        ops.checkpoint(self.cwd)
        self.assertEqual(store.load(store.current_thread(self.cwd))["sessions"][0]["session_id"], "aaa")

    def test_two_live_conversations_refuse_to_guess(self):
        self.conv("aaa")
        self.conv("bbb", age=5)
        with self.assertRaises(SystemExit) as cm:
            ops.checkpoint(self.cwd)
        self.assertIn("--session", str(cm.exception.code))
        self.assertEqual(store.all_threads(), [])

    def test_member_of_current_thread_wins(self):
        self.conv("aaa")
        ops.checkpoint(self.cwd)
        self.conv("bbb")  # another agent starts in the same project
        ops.checkpoint(self.cwd)
        t = store.load(store.current_thread(self.cwd))
        self.assertEqual([s["session_id"] for s in t["sessions"]], ["aaa"])
        self.assertEqual(len(store.all_threads()), 1)

    def test_continue_links_the_successor_not_the_old_session(self):
        self.conv("aaa")
        ops.handoff(self.cwd)
        self.conv("bbb")  # the new conversation after /clear
        ops.cont(self.cwd)
        t = store.load(store.current_thread(self.cwd))
        self.assertEqual([s["session_id"] for s in t["sessions"]], ["aaa", "bbb"])

    def test_continue_with_two_new_conversations_refuses(self):
        self.conv("aaa")
        ops.handoff(self.cwd)
        self.conv("bbb")
        self.conv("ccc")
        with self.assertRaises(SystemExit):
            ops.cont(self.cwd)


class ShimTest(unittest.TestCase):
    def test_runs_from_another_directory(self):
        import subprocess
        p = subprocess.run([sys.executable, os.path.join(ROOT, "super-compact.py"), "--help"],
                           capture_output=True, text=True, cwd=tempfile.gettempdir())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("checkpoint", p.stdout)


if __name__ == "__main__":
    unittest.main()
