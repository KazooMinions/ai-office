"""AI Office as an MCP server, so other tools can walk in and use it.

    claude mcp add ai-office -- ~/.local/bin/office mcp          (Claude Code)
    codex mcp add ai-office -- ~/.local/bin/office mcp           (Codex)

Speaks MCP over stdio (newline-delimited JSON-RPC 2.0): initialize, ping, tools/list,
tools/call. One office session lives as long as the server, so the manager remembers earlier
calls. Calls run one at a time.

Privacy: the caller is usually a cloud model, so anything that quotes a private note is
withheld, exactly as it would be from a cloud agent inside the office.
"""
import asyncio
import json
import sys

import attach
import config
import office as office_mod
from adapters import AGENTS

PROTOCOL = "2025-06-18"

TOOLS = [
    {"name": "office_ask",
     "description": "Ask the AI Office team (a manager model that delegates to Claude, Gemini, GPT and "
                    "Apple's on-device model, then synthesizes one answer). Good for second opinions, "
                    "long-document reading and research. Files can be attached by writing @/abs/path.",
     "inputSchema": {"type": "object", "required": ["prompt"], "properties": {
         "prompt": {"type": "string"},
         "mode": {"type": "string", "enum": ["manager", "equal", "council", "quick", "team"],
                  "description": "manager = the manager answers (quick = itself, team = it delegates); "
                                 "equal = every seat answers; council = opinions, a vote, then every seat works"},
         "cwd": {"type": "string", "description": "project folder the agents may read"}}}},
    {"name": "office_ask_agent",
     "description": "Ask one AI Office agent directly: claude, gemini (large context), gpt (code, math, "
                    "a different opinion) or fm (Apple on-device, small).",
     "inputSchema": {"type": "object", "required": ["agent", "prompt"], "properties": {
         "agent": {"type": "string", "enum": list(AGENTS)},
         "prompt": {"type": "string"},
         "cwd": {"type": "string"}}}},
    {"name": "office_review",
     "description": "Have one or more other models review the uncommitted changes in a git repo (or the "
                    "last commit, or the changes since a ref). Returns their findings.",
     "inputSchema": {"type": "object", "required": ["cwd"], "properties": {
         "cwd": {"type": "string", "description": "the repository"},
         "agents": {"type": "array", "items": {"type": "string", "enum": ["claude", "gemini", "gpt"]}},
         "ref": {"type": "string", "description": "e.g. main or HEAD~3; default: uncommitted changes"}}}},
    {"name": "office_briefing",
     "description": "Read the office's briefing and latest meeting minutes: what the user has been working "
                    "on with the office. Read this before starting related work.",
     "inputSchema": {"type": "object", "properties": {}}},
]

_office = None
_lock = asyncio.Lock()


def _get():
    global _office
    if _office is None:
        from office import Office, QuietSink
        _office = Office(QuietSink())
    return _office


def _briefing() -> str:
    from office import load_minutes
    parts = []
    b = config.VAULT_DIR / "Briefing.md"
    if b.is_file():
        parts.append(b.read_text(encoding="utf-8"))
    m = load_minutes()
    if m:
        parts.append("# Latest minutes\n\n" + m)
    return "\n\n".join(parts) or "No briefing or minutes yet."


async def call_tool(name: str, args: dict) -> tuple[str, bool]:
    if name == "office_briefing":
        return _briefing(), False
    async with _lock:
        o = _get()
        start, first_id = len(o.out.msgs), o.room.last_id()
        if args.get("cwd"):
            err = o.set_project(args["cwd"])
            if err:
                return err, True
        prompt = args.get("prompt", "")
        att = attach.expand(prompt, attach.find(prompt, o.project.root),
                            o.session_dir() / "attachments", o.privacy) if prompt else None
        o.busy = True
        try:
            if name == "office_ask":
                old = (o.mode, o.route_pref)
                if args.get("mode"):
                    o.mode, o.route_pref = office_mod.parse_mode(args["mode"])
                try:
                    await o.handle(prompt, att)
                finally:
                    o.mode, o.route_pref = old
            elif name == "office_ask_agent":
                agent = args.get("agent", "")
                if agent not in o.roster:
                    return f"{agent} isn't available here.", True
                await o.direct(agent, prompt, att)
            elif name == "office_review":
                agents = [a for a in args.get("agents") or [] if a in o.roster]
                await o.review(agents, args.get("ref"))
            else:
                return f"Unknown tool {name}", True
        except Exception as e:                    # AgentError, RuntimeError from git…
            return str(e), True
        finally:
            o.busy = False
        msgs = o.out.msgs[start:]
        answers = [t for s, k, t in msgs if k in ("final", "quick") or k.startswith(("direct", "review", "equal", "council"))]
        errors = [t for s, k, t in msgs if k == "error"]
        text = "\n\n---\n\n".join(answers) if answers else "\n".join(errors) or "No answer."
        private_reply = any(r["private"] and r["speaker"] != "you" for r in o.room.since(first_id))
        if o.privacy.enabled and (private_reply or o.privacy.leaks(text)):
            return "Withheld: the answer quotes the user's private notes, which don't leave the office.", True
        return text, not answers


def _send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


async def handle(msg: dict):
    mid, method, params = msg.get("id"), msg.get("method", ""), msg.get("params") or {}
    if mid is None:                               # a notification: nothing to answer
        return
    try:
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion") or PROTOCOL,
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": "ai-office", "version": "1.0"},
                      "instructions": "AI Office: a team of AI models (Claude, Gemini, GPT, Apple on-device). "
                                      "Use office_briefing to catch up, office_ask for a team answer, "
                                      "office_review for a second pair of eyes on a diff."}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            text, is_error = await call_tool(params.get("name", ""), params.get("arguments") or {})
            result = {"content": [{"type": "text", "text": text}], "isError": is_error}
        else:
            return _send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"no method {method}"}})
        _send({"jsonrpc": "2.0", "id": mid, "result": result})
    except Exception as e:
        _send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)[:500]}})


async def serve():
    tasks = set()
    while True:
        line = await asyncio.to_thread(sys.stdin.readline)
        if not line:
            break
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        t = asyncio.create_task(handle(msg))      # so pings answer during a long call
        tasks.add(t)
        t.add_done_callback(tasks.discard)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    if _office is not None:
        _office.room.end(_office.manager.session_id, None)
    return 0
