import json, os, shutil, subprocess, sys, tempfile, unittest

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
        store.write_json(os.path.join(store.home(), "config.json"), {"save_min_chars": 0, "tail_chars": 2000})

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

    def test_delta_prompt_examples_are_valid_json_lines(self):
        from super_compact import builder
        for want_state in (False, True):
            p = builder.delta_prompt({"language": "English"}, [], "T1–T2", "SEG", want_state)
            out = p[p.index("## Output"):].splitlines()
            rows = [json.loads(line) for line in out if line.startswith("{")]
            self.assertEqual([next(iter(r)) for r in rows], ["language", "node", "status"] + (["state"] if want_state else []))

    def test_index_hierarchy(self):
        nodes = graph.apply_deltas([{"nodes": [
            {"id": "T1", "type": "task", "status": "open", "title": "filho", "parent": "G1"},
            {"id": "G1", "type": "goal", "status": "open", "title": "raiz", "parent": ""}],
            "status_updates": [{"id": "T1", "status": "done"}]}])
        self.assertEqual(graph.index_md(nodes), "- G1 [goal · open] raiz\n  - T1 [task · done] filho")


class FlowTest(Base):
    def test_codex_continues_claude_thread_and_saves_incrementally(self):
        self.session()
        thread, degraded = ops.handoff(self.cwd, "s1", self.tr)
        self.assertIsNone(degraded)
        tid = thread["id"]
        sid = "01a21e61-14c4-7572-b482-d97fe0e15c69"
        sessions = os.path.join(self.tmp, "sessions")
        os.makedirs(sessions)
        rollout = os.path.join(sessions, f"rollout-test-{sid}.jsonl")

        def message(role, text):
            return {"type": "response_item", "payload": {
                "type": "message", "role": role, "content": [{"type": "input_text", "text": text}],
            }}

        write_lines(rollout, [
            {"type": "session_meta", "payload": {"id": sid, "cwd": self.cwd}},
            message("developer", "instruções internas"),
            message("user", "decisão no Codex"),
            {"type": "event_msg", "payload": {"type": "user_message", "message": "decisão no Codex"}},
        ])

        def run(*args):
            env = dict(os.environ, CODEX_THREAD_ID=sid, CODEX_HOME=self.tmp)
            return subprocess.run(
                [sys.executable, os.path.join(ROOT, "super-compact.py"), args[0],
                 "--cwd", self.cwd, "--agent", "codex", *args[1:]],
                env=env, capture_output=True, text=True, encoding="utf-8", check=True,
            ).stdout

        self.assertIn(tid, run("continue", "--format", "file", "--no-link"))
        self.assertIsNone(store.find_session(sid))
        self.assertIn(tid, run("continue", "--format", "file"))
        self.assertEqual(tid, store.find_session(sid))
        run("save", "--force", "--quiet")
        write_lines(rollout, [message("assistant", "resposta no Codex")])
        run("save", "--force", "--quiet")
        session = store.load(tid)["sessions"][-1]
        self.assertEqual(("codex", os.path.getsize(rollout)), (session["agent"], session["offset"]))
        self.assertEqual(["decisão no Codex", "resposta no Codex"],
                         [t["text"] for t in ops.turns(tid) if t["session"] == sid[:8]])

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
        for part in ("resume package", "## State at compaction", "## Index", "- G1 [goal", "## Last turns", tr2):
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
        self.assertIn("Degraded compaction", read(store.path(t["id"], "state.md")))
        self.assertIn("T0012", read(store.path(t["id"], "tail.md")))
        os.environ["FAKE_BUILDER_MODE"] = "ok"
        self.assertIn("built up to T0012", ops.checkpoint(self.cwd, "s1", self.tr))  # turns kept, built later

    def test_repair_call_and_claude_json(self):
        self.session(1)
        os.environ["FAKE_BUILDER_MODE"] = "bad-json"
        ops.checkpoint(self.cwd, "s1", self.tr)
        tid = store.current_thread(self.cwd)
        self.assertTrue(os.path.exists(store.path(tid, "raw", "delta-0001-repair.txt")))
        self.assertEqual(graph.apply_deltas(ops.events(tid))[0]["title"], "Consertada")  # only bad lines repaired
        os.environ["FAKE_BUILDER_MODE"] = "claude-json"
        self.session(1)
        ops.checkpoint(self.cwd, "s1", self.tr)
        log = store.read_jsonl(store.path(tid, "build-log.jsonl"))
        self.assertEqual(log[-1]["cost"], 0.01)

    def test_state_only_handoff_and_chunking(self):
        store.write_json(os.path.join(store.home(), "config.json"), {"save_min_chars": 0, "segment_chars": 1500})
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

    def test_resume_uses_save_after_compact(self):
        self.session(1)
        thread, _ = ops.handoff(self.cwd, "s1", self.tr)
        tid = thread["id"]
        write_lines(self.tr, [user("Start task B"), user("$super-compact-resume")])
        ops.checkpoint(self.cwd, "s1", self.tr, force=True)
        ops.rebuild(tid)
        short = ops.cont(self.cwd, fmt="file", link=False)
        for pack in (short, read(store.path(tid, "continue.md")), ops.cont(self.cwd, link=False),
                     ops.session_start({"source": "clear", "cwd": self.cwd, "session_id": "s2"})):
            self.assertIn("Start task B", pack)
            self.assertIn("T1 [done]", pack)
            self.assertIn("T2 [open]", pack)
        self.assertNotIn("Historical snapshot", short)
        self.assertIn("Historical snapshot", read(store.path(tid, "continue.md")))

    def test_picker_and_resume_without_compact(self):
        write_lines(self.tr, [user("First project task"), user("Investigate the parser")])
        store.write_json(os.path.join(store.home(), "config.json"), {"save_min_chars": 5000})
        ops.checkpoint(self.cwd, "s1", self.tr)
        tid = store.current_thread(self.cwd)
        other = store.new_thread(self.cwd)["id"]
        store.new_thread(self.tmp)
        listing = ops.threads(self.cwd, project_only=True, picker=True)
        self.assertIn("1. [active] Untitled thread", listing)
        self.assertIn("2. First project task", listing)
        self.assertIn("Investigate the parser", listing)
        self.assertIn(other, listing)
        self.assertNotIn("3. ", listing)
        self.assertIn("T0001 through T0002 await processing", ops.cont(self.cwd, thread=tid, link=False))

    def test_legacy_state_and_busy_resume(self):
        self.session(1)
        thread, _ = ops.handoff(self.cwd, "s1", self.tr)
        tid = thread["id"]
        store.update(tid, lambda t: t.pop("last_handoff_seq"))
        store.write_json(os.path.join(store.home(), "config.json"), {"lock_timeout": 0})
        with store.lock(tid, timeout=0):
            with self.assertRaisesRegex(SystemExit, "being updated"):
                ops.cont(self.cwd, session_id="s2")
            self.assertTrue(os.path.exists(store.path(tid, "handoff.pending")))
            self.assertIsNone(store.find_session("s2"))
        self.assertIn("Historical snapshot", ops.cont(self.cwd, link=False))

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
            self.assertIn("another save", ops.checkpoint(self.cwd, "s1", self.tr))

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
            assistant([{"type": "tool_use", "name": "Bash", "input": {"command": "python C:/x/super-compact.py compact"}}]),
            user("/super-compact:compact"),
        ])
        t, _ = ops.handoff(self.cwd, "s1", self.tr)
        state = read(store.path(t["id"], "state.md"))
        self.assertIn("> pedido 0", state)
        self.assertNotIn("rode o super-compact", state)

    def test_jsonl_answer(self):
        os.environ["FAKE_BUILDER_MODE"] = "jsonl"
        self.session(2)
        t, _ = ops.handoff(self.cwd, "s1", self.tr)
        self.assertEqual([n["id"] for n in graph.apply_deltas(ops.events(t["id"]))], ["G1", "T1"])
        self.assertEqual(store.load(t["id"])["language"], "Portuguese")
        self.assertIn("Implementar o núcleo", read(store.path(t["id"], "state.md")))

    def test_jsonl_bad_lines_cost_only_themselves(self):
        os.environ["FAKE_BUILDER_MODE"] = "jsonl-bad"
        self.session(1)
        ops.checkpoint(self.cwd, "s1", self.tr)
        tid = store.current_thread(self.cwd)
        self.assertEqual([n["id"] for n in graph.apply_deltas(ops.events(tid))], ["G1", "T1", "Q1"])
        self.assertIn("Consertada", read(store.path(tid, "raw", "delta-0001-repair.txt")))
        prompt_log = store.read_jsonl(store.path(tid, "build-log.jsonl"))
        self.assertLess(prompt_log[-1]["prompt_chars"], 1000)  # the repair call carries one line, not the answer

    def test_progress_lines(self):
        import io
        self.session(3)
        out = io.StringIO()
        ops.checkpoint(self.cwd, "s1", self.tr, out=out)
        text = out.getvalue()
        self.assertIn("1 call(s) to custom builder (python", text)
        self.assertIn("[1/1] T0001–T0012", text)
        self.assertIn("[1/1] done in", text)
        self.assertIn("recorded up to T0012", text)
        self.assertFalse(os.path.exists(store.path(store.current_thread(self.cwd), "progress.json")))

    def test_status_shows_running_build(self):
        self.session(1)
        ops.checkpoint(self.cwd, "s1", self.tr)
        tid = store.current_thread(self.cwd)
        ops.set_progress(tid, step=2, steps=3, turns="T0100–T0200", started=store.now(), eta_secs=90)
        self.assertRegex(ops.status(self.cwd), r"building  step 2/3 \(T0100–T0200\), about 1 min \d\d s left")

    def test_auto_checkpoint_waits_for_threshold(self):
        store.write_json(os.path.join(store.home(), "config.json"), {"auto_save_chars": 100000})
        self.session(2)
        self.assertIn("below", ops.checkpoint(self.cwd, "s1", self.tr, auto=True))
        self.assertIn("built up to", ops.checkpoint(self.cwd, "s1", self.tr, force=True))

    def test_stop_hook_spawns_auto_checkpoint(self):
        calls = []
        orig = ops.spawn_background
        ops.spawn_background = calls.append
        try:
            ops.stop({"session_id": "s1", "transcript_path": self.tr, "cwd": self.cwd})
        finally:
            ops.spawn_background = orig
        self.assertEqual(calls, [["save", "--cwd", self.cwd, "--quiet", "--session", "s1",
                                  "--transcript", self.tr, "--auto"]])

    def test_config_command_and_default_model(self):
        from super_compact import builder
        self.assertEqual(store.DEFAULT_CONFIG["claude_model"], "claude-haiku-5-5")
        self.assertEqual(store.DEFAULT_CONFIG["codex_model"], "gpt-6-luna")
        store.set_config("model", "claude-sonnet-5-5")  # old name, kept as an alias
        store.set_config("effort", "low")
        os.environ.pop("SUPER_COMPACT_BUILDER")
        try:
            cfg = builder.for_agent(store.config(), "claude-code")
            w = builder.writer(cfg)
            cmd = builder.command(cfg, w["model"])
        finally:
            os.environ["SUPER_COMPACT_BUILDER"] = FAKE
        self.assertEqual(w["label"], "claude-sonnet-5-5 via claude -p")
        self.assertEqual(cmd[cmd.index("--model") + 1], "claude-sonnet-5-5")
        self.assertEqual(cmd[-2:], ["--effort", "low"])
        self.assertNotIn("model", read(os.path.join(store.home(), "config.json")).replace("claude_model", ""))
        self.assertEqual(store.config()["save_min_chars"], 0)  # other keys kept
        with self.assertRaises(SystemExit):
            store.set_config("modle", "x")

    def test_auto_save_off_reads_turns_but_never_calls_the_writer(self):
        store.write_json(os.path.join(store.home(), "config.json"), {"auto_save_chars": 0})
        self.session(3)
        log = os.path.join(self.tmp, "builder.log")
        os.environ["FAKE_BUILDER_LOG"] = log
        try:
            store.set_config("auto_save", "false")
            msg = ops.checkpoint(self.cwd, "s1", self.tr, auto=True)  # what the Stop hook runs
            self.assertIn("auto_save off", msg)
            self.assertFalse(os.path.exists(log))  # no writer call
            tid = store.current_thread(self.cwd)
            self.assertEqual(store.load(tid)["next_turn"], 13)  # turns were read for the status bar
            os.environ["CLAUDE_PLUGIN_OPTION_AUTO_SAVE"] = "true"  # plugin setting wins over config.json
            self.assertIn("built up to", ops.checkpoint(self.cwd, "s1", self.tr, auto=True))
            self.assertTrue(os.path.exists(log))
        finally:
            os.environ.pop("CLAUDE_PLUGIN_OPTION_AUTO_SAVE", None)
            os.environ.pop("FAKE_BUILDER_LOG", None)

    def test_status_file_for_the_bar(self):
        from super_compact import statusfile
        self.session(3)
        ops.checkpoint(self.cwd, "s1", self.tr, auto=True)  # below auto_save_chars: read only
        data = store.read_json(statusfile.path("s1"))
        self.assertEqual(data["unsaved"]["messages"], 6)  # user + assistant only, no tool calls/results
        self.assertGreater(data["unsaved"]["tokens"], 0)
        self.assertAlmostEqual(data["next_save"], data["unsaved"]["chars"] / 60000, places=2)
        self.assertEqual(data["status_line"], list(store.STATUS_ITEMS))
        self.assertIsNone(data["building"])
        ops.checkpoint(self.cwd, "s1", self.tr, force=True)
        data = store.read_json(statusfile.path("s1"))
        self.assertEqual(data["unsaved"], {"chars": 0, "tokens": 0, "messages": 0})
        ops.handoff(self.cwd, "s1", self.tr)
        self.assertEqual(store.read_json(statusfile.path("s1"))["pending"], {"degraded": False})

    def test_compact_warn_setting(self):
        self.assertEqual(store.config()["compact_warn"], 85)
        for given, want in (("90", 90), ("50", 50), ("99", 99), ("95%", 95), ("off", 0), ("0", 0)):
            store.set_config("compact_warn", given)
            self.assertEqual(store.config()["compact_warn"], want)
        for bad in ("49", "100", "abc", "", "12.5"):
            with self.assertRaises(SystemExit, msg=bad):
                store.set_config("compact_warn", bad)
        self.assertEqual(store.config()["compact_warn"], 0)  # a refused value changes nothing
        self.assertIn("compact_warn", [s["key"] for s in store.user_settings()])

    def test_last_save_in_the_status_file(self):
        from super_compact import statusfile
        self.session(3)
        ops.checkpoint(self.cwd, "s1", self.tr, auto=True)
        data = store.read_json(statusfile.path("s1"))
        self.assertIsNone(data["last_save"])
        self.assertEqual(data["compact_warn"], 85)
        os.environ["FAKE_BUILDER_MODE"] = "fail"
        ops.checkpoint(self.cwd, "s1", self.tr, force=True)
        ls = store.read_json(statusfile.path("s1"))["last_save"]
        self.assertFalse(ls["ok"])
        self.assertTrue(0 < len(ls["error"]) <= 80 and "\n" not in ls["error"])
        self.assertGreater(ls["at"], 0)
        os.environ["FAKE_BUILDER_MODE"] = "ok"
        ops.checkpoint(self.cwd, "s1", self.tr, force=True)
        ls = store.read_json(statusfile.path("s1"))["last_save"]
        self.assertTrue(ls["ok"])
        self.assertNotIn("error", ls)
        os.environ["FAKE_BUILDER_MODE"] = "fail"  # a degraded compaction counts as failed
        self.session(1)
        ops.handoff(self.cwd, "s1", self.tr)
        self.assertFalse(store.read_json(statusfile.path("s1"))["last_save"]["ok"])

    def test_config_change_refreshes_the_status_files(self):
        from super_compact import cli, statusfile
        self.session(2)
        ops.checkpoint(self.cwd, "s1", self.tr, auto=True)
        self.assertEqual(store.read_json(statusfile.path("s1"))["status_line"], list(store.STATUS_ITEMS))
        cli.main(["config", "status_line", "model,unsaved-tokens"])
        self.assertEqual(store.read_json(statusfile.path("s1"))["status_line"], ["model", "unsaved-tokens"])
        cli.main(["config", "--reset", "status_line"])
        self.assertEqual(store.read_json(statusfile.path("s1"))["status_line"], list(store.STATUS_ITEMS))

    def test_status_line_plugin_option(self):
        os.environ["CLAUDE_PLUGIN_OPTION_STATUS_LINE"] = '["unsaved-tokens", "model"]'
        try:
            self.assertEqual(store.config()["status_line"], ["unsaved-tokens", "model"])
            os.environ["CLAUDE_PLUGIN_OPTION_STATUS_LINE"] = "model, next-save"
            self.assertEqual(store.config()["status_line"], ["model", "next-save"])
        finally:
            os.environ.pop("CLAUDE_PLUGIN_OPTION_STATUS_LINE", None)

    def test_plugin_model_option_and_placeholder(self):
        os.environ["CLAUDE_PLUGIN_OPTION_MODEL"] = "${user_config.model}"  # unsubstituted: ignored
        try:
            self.assertEqual(store.config()["claude_model"], "claude-haiku-5-5")
            os.environ["CLAUDE_PLUGIN_OPTION_MODEL"] = "claude-sonnet-5-5"
            self.assertEqual(store.config()["claude_model"], "claude-sonnet-5-5")
            self.assertEqual(store.config()["codex_model"], "gpt-6-luna")  # the plugin setting is Claude Code's
        finally:
            os.environ.pop("CLAUDE_PLUGIN_OPTION_MODEL", None)

    def test_user_settings_validation(self):
        cfgp = os.path.join(store.home(), "config.json")
        for raw, want in (("60000", 60000), ("60k", 60000), ("5K", 5000), ("500k", 500000), ("7.5k", 7500)):
            store.set_config("auto_save_chars", raw)
            self.assertEqual(store.config()["auto_save_chars"], want)
        for bad in ("1.5k", "4999", "501k", "abc", "", "nan", "-60k", "k"):
            with self.assertRaises(SystemExit, msg=bad):
                store.set_config("auto_save_chars", bad)
        self.assertEqual(store.config()["auto_save_chars"], 7500)  # a refused value changes nothing
        for raw, want in (("on", True), ("off", False), ("TRUE", True), ("no", False), ("1", True), ("0", False),
                          ("yes", True), ("false", False)):
            store.set_config("auto_save", raw)
            self.assertIs(store.config()["auto_save"], want)
        for bad in ("maybe", "", "2"):
            with self.assertRaises(SystemExit):
                store.set_config("auto_save", bad)
        store.set_config("codex_model", "gpt-x")
        store.set_config("claude_model", " claude-sonnet-5-5 ")
        self.assertEqual((store.config()["codex_model"], store.config()["claude_model"]), ("gpt-x", "claude-sonnet-5-5"))
        for key in ("claude_model", "codex_model", "model"):
            for bad in ("", "   "):
                with self.assertRaises(SystemExit):
                    store.set_config(key, bad)
        store.set_config("status_line", "unsaved-tokens, model")  # order kept
        self.assertEqual(store.config()["status_line"], ["unsaved-tokens", "model"])
        store.set_config("status_line", '["eta","step"]')
        self.assertEqual(store.config()["status_line"], ["eta", "step"])
        store.set_config("status_line", "next-save eta")
        self.assertEqual(store.config()["status_line"], ["next-save", "eta"])
        store.set_config("status_line", "[]")
        self.assertEqual(store.config()["status_line"], [])
        store.set_config("status_line", "")
        self.assertEqual(store.config()["status_line"], [])
        for bad in ("model, bogus", "model model", '["eta", "eta"]'):
            with self.assertRaises(SystemExit) as cm:
                store.set_config("status_line", bad)
            self.assertTrue(str(cm.exception))
        with self.assertRaises(SystemExit) as cm:
            store.set_config("status_line", "bogus")
        self.assertIn("accepted: model, unsaved-tokens", str(cm.exception))
        self.assertEqual(store.config()["status_line"], [])
        store.set_config("segment_chars", "1000")  # advanced keys: JSON-parsed, unvalidated
        self.assertEqual(store.read_json(cfgp)["segment_chars"], 1000)

    def test_config_reset_and_sources(self):
        self.assertEqual(store.source("auto_save_chars"), "default")
        store.set_config("auto_save_chars", "30k")
        store.set_config("model", "claude-sonnet-5-5")
        self.assertEqual(store.source("auto_save_chars"), "config.json")
        self.assertEqual(store.source("claude_model"), "config.json")
        store.reset_config("auto_save_chars")
        store.reset_config("model")  # alias
        self.assertEqual(store.config()["auto_save_chars"], 60000)
        self.assertEqual(store.config()["claude_model"], "claude-haiku-5-5")
        self.assertEqual(store.source("auto_save_chars"), "default")
        self.assertNotIn("claude_model", store.read_json(os.path.join(store.home(), "config.json")))
        with self.assertRaises(SystemExit):
            store.reset_config("nope")

    def test_config_json_and_cli(self):
        from super_compact import cli
        import contextlib, io

        def run(*args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cli.main(["config", *args])
            return out.getvalue()
        data = json.loads(run("--json"))
        self.assertEqual([d["key"] for d in data], list(store.USER_SETTINGS))
        for d in data:
            self.assertEqual(set(d), {"key", "value", "source", "description", "accepted"})
            self.assertEqual(d["source"], "default")
        self.assertIn("60k", [d for d in data if d["key"] == "auto_save_chars"][0]["accepted"])
        self.assertEqual(run("auto_save_chars", "45k").strip(), "45000")
        self.assertEqual(run("auto_save_chars").strip(), "45000")
        text = run()
        self.assertLess(text.index("auto_save_chars"), text.index("advanced"))
        self.assertIn("[config.json]", text)
        self.assertIn("(builder: claude-code)", text)
        run("--reset", "auto_save_chars")
        self.assertEqual(run("auto_save_chars").strip(), "60000")
        with self.assertRaises(SystemExit):
            run("--reset")
        os.environ["CLAUDE_PLUGIN_OPTION_AUTO_SAVE"] = "false"
        try:
            self.assertEqual([d["source"] for d in json.loads(run("--json")) if d["key"] == "auto_save"], ["plugin option"])
        finally:
            os.environ.pop("CLAUDE_PLUGIN_OPTION_AUTO_SAVE", None)

    def test_plugin_option_only_wins_when_set(self):
        store.set_config("claude_model", "claude-sonnet-5-5")
        store.set_config("auto_save", "off")
        store.set_config("status_line", "model")
        env = {k: os.environ.pop(k, None) for k in ("CLAUDE_PLUGIN_OPTION_MODEL", "CLAUDE_PLUGIN_OPTION_AUTO_SAVE",
                                                    "CLAUDE_PLUGIN_OPTION_STATUS_LINE")}
        try:
            for v in ("", "  ", "${user_config.model}"):  # unset-like values never override config.json
                os.environ["CLAUDE_PLUGIN_OPTION_MODEL"] = v
                os.environ["CLAUDE_PLUGIN_OPTION_AUTO_SAVE"] = v
                os.environ["CLAUDE_PLUGIN_OPTION_STATUS_LINE"] = v
                cfg = store.config()
                self.assertEqual((cfg["claude_model"], cfg["auto_save"], cfg["status_line"]),
                                 ("claude-sonnet-5-5", False, ["model"]))
            os.environ["CLAUDE_PLUGIN_OPTION_MODEL"] = "claude-opus-x"
            os.environ["CLAUDE_PLUGIN_OPTION_AUTO_SAVE"] = "true"
            cfg = store.config()
            self.assertEqual((cfg["claude_model"], cfg["auto_save"]), ("claude-opus-x", True))
            self.assertEqual(cfg["status_line"], ["model"])
        finally:
            for k, v in env.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v
        manifest = json.loads(read(os.path.join(ROOT, ".claude-plugin", "plugin.json")))
        for opt in manifest["userConfig"].values():
            self.assertNotIn("default", opt)

    def fake_cli(self, seen):
        from super_compact import builder
        orig = builder.command

        def run(cfg, model, last_message=None):
            real = orig(dict(cfg, builder=None), model, last_message)
            seen.append(real)
            return json.loads(FAKE) + real[1:]  # the agent CLI's real arguments, fake binary
        return orig, run

    def codex_cfg(self, notices=None):
        from super_compact import builder
        codex_home = os.path.join(self.tmp, "codex-home")
        os.makedirs(codex_home, exist_ok=True)
        with open(os.path.join(codex_home, "config.toml"), "w", encoding="utf-8") as f:
            f.write('model = "gpt-6.2-sol"\n')
        os.environ["CODEX_HOME"] = codex_home
        return builder.for_agent(store.config(), "codex", notices.append if notices is not None else None)

    def run_writer(self, mode, calls=1):
        from super_compact import builder
        self.session(1)
        ops.checkpoint(self.cwd, "s1", self.tr)
        tid = store.current_thread(self.cwd)
        seen, notices = [], []
        orig, fake = self.fake_cli(seen)
        builder.command = fake
        os.environ.pop("SUPER_COMPACT_BUILDER")
        os.environ["FAKE_BUILDER_MODE"] = mode
        try:
            cfg = self.codex_cfg(notices)
            results = [builder.call(tid, "a prompt", f"t{i}", cfg) for i in range(calls)]
            label = builder.writer(cfg)["label"]  # while the real agent CLI is configured
        finally:
            builder.command = orig
            os.environ["SUPER_COMPACT_BUILDER"] = FAKE
            os.environ.pop("CODEX_HOME", None)
        return tid, seen, notices, results, label

    def test_codex_writes_through_codex_exec_with_its_cheap_model(self):
        tid, seen, notices, results, label = self.run_writer("jsonl")
        self.assertEqual(label, "gpt-6-luna via codex exec")
        argv = seen[0]
        self.assertEqual(argv[:3], ["codex", "exec", "-"])
        for flag in ("--ephemeral", "--sandbox", "-o"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-6-luna")
        self.assertIn("```json", results[0])  # read from the -o file, not from the event stream
        rec = store.read_jsonl(store.path(tid, "build-log.jsonl"))[-1]
        self.assertEqual((rec["agent"], rec["writer"]), ("codex", "gpt-6-luna"))
        self.assertEqual(notices, [])

    def test_refused_model_falls_back_to_the_active_one_and_says_so(self):
        tid, seen, notices, results, label = self.run_writer("refuse-model", calls=2)
        self.assertEqual(len(seen), 3)  # refused, fallback, then the next call goes straight to the active model
        self.assertNotIn("-m", seen[1])
        self.assertNotIn("-m", seen[2])
        self.assertEqual(len(notices), 1)
        self.assertIn("gpt-6-luna is not available to codex exec; writing with gpt-6.2-sol instead", notices[0])
        self.assertIn("config codex_model", notices[0])
        self.assertEqual(label, "gpt-6.2-sol via codex exec (fallback: gpt-6-luna unavailable)")
        log = store.read_jsonl(store.path(tid, "build-log.jsonl"))
        self.assertTrue(any("notice" in r for r in log))
        self.assertEqual(log[-1]["writer"], "active:gpt-6.2-sol")

    def test_real_model_refusals_are_recognized(self):
        from super_compact.builder import MODEL_REFUSED
        real = [  # verbatim from claude -p and codex exec with a nonexistent model (2026-11-27)
            '[claude-code:unrecognized_model] {"model":"claude-nonexistent-9","query_source":"sdk"}',
            "There's an issue with the selected model (claude-nonexistent-9). It may not exist or you may "
            "not have access to it. Run --model to pick a different model.",
            "ERROR: The 'gpt-nonexistent-9' model is not supported when using Codex with a ChatGPT account.",
        ]
        for text in real:
            self.assertTrue(MODEL_REFUSED.search(text), text)
        for text in ("builder timed out", "rate limit exceeded, retry later", "API Error: 529 overloaded"):
            self.assertFalse(MODEL_REFUSED.search(text), text)  # other failures must not switch models

    def test_status_names_the_writers(self):
        self.session(1)
        ops.checkpoint(self.cwd, "s1", self.tr)
        os.environ.pop("SUPER_COMPACT_BUILDER")
        try:
            text = ops.status(self.cwd)
        finally:
            os.environ["SUPER_COMPACT_BUILDER"] = FAKE
        self.assertIn("claude-code: claude-haiku-5-5 via claude -p", text)
        self.assertIn("codex: gpt-6-luna via codex exec", text)

    def test_compact_request_detection(self):
        def turns(cmd):
            return [{"id": "T0001", "kind": "user", "text": "faz isso"}, {"id": "T0002", "kind": "tool", "text": f"Bash(command={cmd})"}]
        self.assertTrue(ops.is_handoff_request(turns('python "C:/a/super-compact.py" compact --cwd x'), 0))
        self.assertFalse(ops.is_handoff_request(turns("python C:/a/super-compact.py status --cwd C:/Apps/super-compact"), 0))
        self.assertFalse(ops.is_handoff_request(turns("grep -n compact super_compact/ops.py"), 0))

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


class HookTest(Base):
    def handoff(self, n=3):
        self.session(n)
        t, _ = ops.handoff(self.cwd, "s1", self.tr)
        return t["id"]

    def payload(self, **kw):
        return {"session_id": "s2", "transcript_path": os.path.join(self.tmp, "s2.jsonl"), "cwd": self.cwd,
                "hook_event_name": "SessionStart", "source": "clear", **kw}

    def test_clear_after_handoff_injects_package(self):
        tid = self.handoff()
        pack = ops.session_start(self.payload())
        self.assertIn("## State at compaction", pack)
        self.assertLessEqual(len(pack), store.config()["inject_chars"])
        self.assertFalse(os.path.exists(store.path(tid, "handoff.pending")))
        self.assertEqual([s["session_id"] for s in store.load(tid)["sessions"]], ["s1", "s2"])
        self.assertEqual(ops.session_start(self.payload(session_id="s3")), "")  # consumed once

    def test_big_package_points_to_file(self):
        store.write_json(os.path.join(store.home(), "config.json"), {"save_min_chars": 0, "tail_chars": 50000})
        tid = self.handoff(30)
        pack = ops.session_start(self.payload())
        self.assertLessEqual(len(pack), 9500)
        self.assertIn("Read this first", pack)
        self.assertIn("## Last turns", read(store.path(tid, "continue.md")))

    def test_ignored_without_pending_or_when_stale_or_startup(self):
        self.assertEqual(ops.session_start(self.payload()), "")
        tid = self.handoff()
        self.assertEqual(ops.session_start(self.payload(source="startup")), "")
        hp = store.read_json(store.path(tid, "handoff.pending"))
        hp["ts"] = "2020-01-01T00:00:00"
        store.write_json(store.path(tid, "handoff.pending"), hp)
        self.assertEqual(ops.session_start(self.payload()), "")

    def test_cli_hook_prints_json_and_never_fails(self):
        import subprocess
        self.handoff()
        shim = os.path.join(ROOT, "super-compact.py")
        p = subprocess.run([sys.executable, shim, "hook", "session-start"], input=json.dumps(self.payload()).encode(),
                           capture_output=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        out = json.loads(p.stdout.decode("utf-8"))
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("resume package", out["hookSpecificOutput"]["additionalContext"])
        p = subprocess.run([sys.executable, shim, "hook", "session-start"], input=b"not json", capture_output=True)
        self.assertEqual((p.returncode, p.stdout), (0, b""))
        self.assertIn("JSONDecodeError", read(os.path.join(store.home(), "hook-errors.log")))


class PluginTest(unittest.TestCase):
    def test_manifest_hooks_and_skills(self):
        self.assertEqual(json.loads(read(os.path.join(ROOT, ".claude-plugin", "plugin.json")))["name"], "super-compact")
        hooks = json.loads(read(os.path.join(ROOT, "hooks", "hooks.json")))["hooks"]
        self.assertIn("hook session-start", hooks["SessionStart"][0]["hooks"][0]["command"])
        for name in ("compact", "save", "resume", "status"):
            text = read(os.path.join(ROOT, "skills", name, "SKILL.md"))
            self.assertIn("${CLAUDE_PLUGIN_ROOT}/super-compact.py", text)
            self.assertNotIn("handoff", text)
            self.assertIn("disable-model-invocation: true", text)
        # /super-compact-config is a command of the hooks module (a pane), so no skill may take its name
        self.assertFalse(os.path.exists(os.path.join(ROOT, "skills", "config")))
        self.assertEqual(json.loads(read(os.path.join(ROOT, "hooks", "hooks.json")))["modules"], ["./index.ts"])
        self.assertEqual(json.loads(read(os.path.join(ROOT, ".claude-plugin", "plugin.json")))["types"], "./types/index.d.ts")


class ShimTest(unittest.TestCase):
    def test_runs_from_another_directory(self):
        import subprocess
        p = subprocess.run([sys.executable, os.path.join(ROOT, "super-compact.py"), "--help"],
                           capture_output=True, text=True, cwd=tempfile.gettempdir())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("compact", p.stdout)
        self.assertIn("resume", p.stdout)


if __name__ == "__main__":
    unittest.main()
