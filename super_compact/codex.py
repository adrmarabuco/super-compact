"""Read Codex rollout transcripts as normalized turns."""
import json
import os
from pathlib import Path
from uuid import UUID

from . import claude_code, store

AGENT = "codex"


def locate(cwd, session_id=None, transcript=None):
    session_id = session_id or os.environ.get("CODEX_THREAD_ID")
    try:
        session_id = str(UUID(session_id or ""))
    except ValueError:
        raise SystemExit("pass a valid Codex session UUID with --session") from None
    if transcript:
        paths = [Path(transcript)]
    else:
        root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        paths = sorted((root / "sessions").rglob(f"rollout-*-{session_id}.jsonl"))
    matches = []
    for path in paths:
        try:
            with path.open("rb") as f:
                record = json.loads(f.readline())
        except (OSError, ValueError):
            continue
        meta = record.get("payload", {}) if record.get("type") == "session_meta" else {}
        if meta.get("id") == session_id and meta.get("cwd") and (
            transcript or store.norm_cwd(meta["cwd"]) == store.norm_cwd(cwd)
        ):
            matches.append(str(path.resolve()))
    if len(matches) != 1:
        raise SystemExit(f"expected one Codex rollout for {session_id}; pass --transcript")
    return session_id, matches[0]


def entry_turns(record):
    if record.get("type") != "response_item":
        return []
    item = record.get("payload") or {}
    kind = item.get("type")
    role = item.get("role")
    if kind == "message" and role in ("user", "assistant"):
        text = "\n".join(
            block["text"] for block in item.get("content", [])
            if block.get("type") in ("input_text", "output_text") and block.get("text")
            and not (role == "user" and block["text"].lstrip().startswith(("<environment_context>", "# AGENTS.md instructions")))
        ).strip()
        if text:
            return [(role, text, None)]
    if kind in ("function_call", "custom_tool_call"):
        args = item.get("arguments", item.get("input"))
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                pass
        name = item.get("name")
        path = (args.get("file_path") or args.get("path")) if isinstance(args, dict) else None
        return [("tool", f"{name}({claude_code.tool_args(args)})", {"tool": name, "file_path": path})]
    if kind in ("function_call_output", "custom_tool_call_output"):
        return [("result", claude_code.result_text({"content": item.get("output")}), None)]
    return []


def read(path, offset):
    return claude_code.read(path, offset, entry_turns)
