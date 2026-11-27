"""Stand-in for the LLM builder in tests: reads the prompt on stdin, prints canned JSON.

FAKE_BUILDER_MODE: "ok" (default) | "bad-json" (first answer is broken; repair works) | "fail" (exit 1)
| "claude-json" (wraps the answer like `claude -p --output-format json`).
Each delta answer reuses the id "T1" on purpose, so the caller's renumbering is exercised.
"""
import json, os, sys

prompt = sys.stdin.read()
mode = os.environ.get("FAKE_BUILDER_MODE", "ok")
log = os.environ.get("FAKE_BUILDER_LOG")
if log:
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps({"chars": len(prompt), "head": prompt[:120]}) + "\n")

argv = sys.argv[1:]
if mode == "refuse-model" and ("--model" in argv or "-m" in argv):
    sys.stderr.write("Error: model 'gpt-6-luna' is not available for this account\n")
    sys.exit(1)

if mode == "fail":
    sys.stderr.write("fake builder failure\n")
    sys.exit(1)

if "fails to parse" in prompt:
    answer = {"language": "Portuguese", "nodes": [{"id": "T1", "type": "task", "title": "Reparado", "status": "open"}],
              "status_updates": []}
elif prompt.startswith("A working session"):
    answer = {"current_task": "Tarefa do estado", "next_step": "Rodar os testes",
              "unvalidated": ["parser novo"], "constraints": ["não commitar"]}
else:
    answer = {"language": "Portuguese",
              "nodes": [{"id": "G1", "type": "goal", "parent": "", "title": "Objetivo", "summary": "Meta.",
                         "status": "open", "time": "2026-11-27T10:00", "refs": ["T0001"]},
                        {"id": "T1", "type": "task", "parent": "G1", "title": "Tarefa", "summary": "Fazer.",
                         "status": "open", "time": "2026-11-27T10:01", "refs": ["T0002"]}],
              "status_updates": [{"id": "T1", "status": "done", "reason": "feito"}, {"id": "Z9", "status": "done"}]}
    if "State block" in prompt:
        answer["state"] = {"current_task": "Implementar o núcleo", "next_step": "Escrever testes",
                           "unvalidated": ["handoff"], "constraints": ["não commitar"]}

text = "```json\n" + json.dumps(answer, ensure_ascii=False) + "\n```"
if mode in ("jsonl", "jsonl-bad") and "nodes" in answer:
    lines = [{"language": answer["language"]}] + [{"node": n} for n in answer["nodes"]] + \
            [{"status": u} for u in answer["status_updates"]] + ([{"state": answer["state"]}] if "state" in answer else [])
    rows = [json.dumps(r, ensure_ascii=False) for r in lines]
    if mode == "jsonl-bad":
        rows[1] = rows[1].replace('", "type"', '"; "type"')  # the local fix handles this one
        rows.append('{"node": {"id": "Q1", "type": "open_question", "title": "Quebrada" "status": "open"}}')
    text = "```jsonl\n" + "\n".join(rows) + "\n```"
if "fails to parse" in prompt and "one JSON object per line" in prompt:
    text = '```jsonl\n{"node": {"id": "Q1", "type": "open_question", "title": "Consertada", "status": "open"}}\n```'
if mode == "bad-json" and "fails to parse" not in prompt:
    text = '```json\n{"nodes": [ {"id": "T1",, } ]}\n```'
if mode == "claude-json":
    text = json.dumps({"type": "result", "is_error": False, "result": text, "total_cost_usd": 0.01,
                       "usage": {"output_tokens": 10}})
sys.stdout.reconfigure(encoding="utf-8")
if "-o" in argv:  # codex exec writes the final message to the -o file
    with open(argv[argv.index("-o") + 1], "w", encoding="utf-8") as f:
        f.write(text)
    text = "codex exec event stream (ignored)\n"
sys.stdout.write(text)
