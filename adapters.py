"""One async wrapper per official CLI, all with the same interface: ask(prompt, context) -> Result.

Only official CLIs (and Apple's own FoundationModels framework) are used. No tokens are read
out of them. Each agent has:
  tier       "cloud" (text leaves the Mac) or "local" (on-device); see privacy.py
  model      which model to ask for (None = the CLI's default)
  for_manager()  a copy set up to sit in the manager seat

ask() also takes:
  progress   callback(str) for live status ("Read snake.py", "$ pytest", "writing")
  cwd        folder to run in (default config.WORKSPACE); in write mode, the agent's worktree
  write      let the agent edit files in cwd (claude acceptEdits, codex workspace-write,
             agy accept-edits). fm never writes.
  test_cmd   write mode: the project's test command, which the agent may run
"""
import asyncio
import copy
import json
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass, field

import config

# Subscription limits the CLIs report while they run, e.g. LIMITS["claude"]["seven_day"] =
# {"used": 0.77, "resets": 1796396400}. Shown by /usage.
LIMITS: dict[str, dict] = {}


class AgentError(Exception):
    pass


class Result(str):
    """The reply text (it *is* a str), plus whatever usage numbers the CLI reported."""
    in_tokens: int | None = None
    out_tokens: int | None = None
    cost_usd: float | None = None

    @classmethod
    def of(cls, text, in_tokens=None, out_tokens=None, cost_usd=None) -> "Result":
        r = cls(text.strip())
        r.in_tokens, r.out_tokens, r.cost_usd = in_tokens, out_tokens, cost_usd
        return r


def _short_error(text: str) -> str:
    """CLIs dump logs on failure; keep the last meaningful line."""
    lines = [l.strip() for l in text.strip().splitlines() if l.strip()]
    for l in reversed(lines):
        if l.startswith("ERROR:") or "error" in l.lower():
            return l[:400]
    return (lines[-1] if lines else "no output")[:400]


async def _run(cmd: list[str], stdin: str | None, timeout: int, cwd, check: bool = True,
               on_line=None) -> str:
    """Run a CLI. on_line(str) sees each stdout line as it arrives (for live progress)."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(cwd),
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=64 * 1024 * 1024,                # one JSON event can be a whole long answer
    )

    async def feed():
        if stdin is not None:
            try:
                proc.stdin.write(stdin.encode())
                await proc.stdin.drain()
            finally:
                proc.stdin.close()

    async def pump():
        feeder = asyncio.create_task(feed())
        err_task = asyncio.create_task(proc.stderr.read())
        chunks = []
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            chunks.append(line)
            if on_line:
                try:
                    on_line(line.decode(errors="replace"))
                except Exception:              # a progress display bug must not kill the call
                    pass
        await feeder
        err = await err_task
        await proc.wait()
        return b"".join(chunks), err

    try:
        out, err = await asyncio.wait_for(pump(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise AgentError(f"{os.path.basename(cmd[0])} timed out after {timeout}s")
    except asyncio.CancelledError:   # user pressed Esc: don't leave the CLI running
        proc.kill()
        raise
    if check and proc.returncode != 0:
        raise AgentError(f"{os.path.basename(cmd[0])}: " + _short_error((err or out).decode(errors="replace")))
    return out.decode(errors="replace")


def rules(write: bool = False) -> str:
    return config.WRITE_RULES if write else config.HOUSE_RULES


def _compose(prompt: str, context: str, limit: int | None = None, write: bool = False,
             test_cmd: str | None = None) -> str:
    if limit and len(context) > limit:
        context = "…(cut)…\n" + context[-limit:]
    parts = [rules(write)]
    if context:
        parts.append("## Context\n" + context)
    if write and test_cmd:
        parts.append(f"## Test command\n`{test_cmd}` (run it from your current folder)")
    parts.append("## Your task\n" + prompt)
    return "\n\n".join(parts)


def _say(progress, text):
    if progress and text:
        progress(" ".join(str(text).split())[:60])


def _tool_label(name: str, inp: dict) -> str:
    """'Read snake.py', '$ pytest -q', 'Grep TODO' from a tool call."""
    if inp.get("pattern"):                        # Glob / Grep: the pattern says more than the folder
        return f"{name} {inp['pattern']}"
    for key in ("file_path", "path", "notebook_path"):
        if inp.get(key):
            return f"{name} {os.path.basename(str(inp[key]))}"
    if inp.get("command"):
        return f"$ {inp['command']}"
    for key in ("pattern", "query", "url"):
        if inp.get(key):
            return f"{name} {inp[key]}"
    return name


@dataclass
class Agent:
    name: str          # roster name the manager uses
    binary: str
    color: str         # ANSI colour for the plain feed
    tier: str = "cloud"
    model: str | None = None
    can_manage: bool = True
    can_write: bool = True         # can edit files in write mode
    has_tools: bool = True         # can open files itself (else attachments are given as text)
    persistent: bool = False       # set by for_manager() when the CLI can resume a session
    session_id: str | None = None
    add_dirs: list = field(default_factory=list)   # extra folders it may read (attachments)

    @property
    def available(self) -> bool:
        return shutil.which(self.binary) is not None

    async def version(self) -> str:
        try:
            out = await _run([self.binary, "--version"], None, 10, config.ROOT)
            return out.strip().splitlines()[0] if out.strip() else "?"
        except (AgentError, OSError):
            return "?"

    async def list_models(self) -> list[str]:
        return []

    def for_manager(self) -> "Agent":
        m = copy.copy(self)
        m.session_id = None
        return m

    async def ask(self, prompt: str, context: str = "", timeout: int = config.WORKER_TIMEOUT_S,
                  raw: bool = False, progress=None, cwd=None, write: bool = False,
                  test_cmd: str | None = None) -> Result:
        raise NotImplementedError


@dataclass
class ClaudeAgent(Agent):
    """claude -p ... --output-format stream-json. As manager it keeps a session and --resumes it.

    --strict-mcp-config and our own --system-prompt keep each call lean: without them every
    call loads Claude Code's full system prompt and all MCP servers (~85k tokens for "pong").
    The stream gives live progress (tool calls) and rate_limit_event, which says how much of
    the subscription's 5-hour / 7-day limit is used.
    """
    tools: str | None = "Read,Glob,Grep,WebSearch,WebFetch"   # None = all, "" = no tools
    system: str = "You are a member of AI Office, a team of AI agents working for one user."
    deny: list = field(default_factory=list)                  # permission rules, e.g. Read(//path)

    async def list_models(self):
        return ["opus", "sonnet", "haiku", "fable"]

    def for_manager(self):
        m = super().for_manager()
        m.tools, m.persistent, m.name = "", True, "manager"
        m.system = ("You are the senior manager of AI Office, a team of AI agents working for one "
                    "user. You plan, delegate and review.")
        return m

    async def ask(self, prompt, context="", timeout=config.WORKER_TIMEOUT_S, raw=False,
                  progress=None, cwd=None, write=False, test_cmd=None):
        tools = self.tools
        cmd = [self.binary, "-p", "--output-format", "stream-json", "--verbose",
               "--strict-mcp-config", "--disable-slash-commands",
               "--system-prompt", self.system + "\n\n" + rules(write)]
        if write:
            tools = "Read,Glob,Grep,Edit,Write,MultiEdit,Bash"
            allowed = ["Bash(git diff:*)", "Bash(git status:*)", "Bash(ls:*)"]
            if test_cmd:
                allowed.append(f"Bash({test_cmd}:*)")
            cmd += ["--permission-mode", "acceptEdits", "--allowedTools", *allowed]
        else:
            cmd += ["--permission-mode", "default"]
        if self.model:
            cmd += ["--model", self.model]
        if tools is not None:
            cmd += ["--tools", tools]
        if self.deny and tools:
            cmd += ["--disallowedTools", *self.deny]
        for d in self.add_dirs:
            cmd += ["--add-dir", str(d)]
        if self.persistent and self.session_id:
            cmd += ["--resume", self.session_id]
        text = prompt if raw else _compose(prompt, context, write=write, test_cmd=test_cmd)
        final: dict = {}

        def on_line(line):
            ev = json.loads(line)
            t = ev.get("type")
            if t == "assistant":
                for c in (ev.get("message") or {}).get("content") or []:
                    if c.get("type") == "tool_use":
                        _say(progress, _tool_label(c.get("name", "tool"), c.get("input") or {}))
                    elif c.get("type") == "text":
                        _say(progress, "writing")
            elif t == "rate_limit_event":
                info = ev.get("rate_limit_info") or {}
                if info.get("rateLimitType"):
                    LIMITS.setdefault("claude", {})[info["rateLimitType"]] = {
                        "used": info.get("utilization"), "resets": info.get("resetsAt"),
                        "status": info.get("status"), "seen": time.time()}
            elif t == "result":
                final.update(ev)

        # check=False: on failure claude still prints a result event that says why (e.g. usage limit)
        out = await _run(cmd, text, timeout, cwd or config.WORKSPACE, check=False, on_line=on_line)
        if not final:
            raise AgentError("claude: " + _short_error(out))
        if final.get("is_error"):
            raise AgentError(f"claude: {final.get('result') or final.get('api_error') or 'error'}")
        if self.persistent:
            self.session_id = final.get("session_id", self.session_id)
        u = final.get("usage") or {}
        tin = sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens",
                                          "cache_read_input_tokens"))
        return Result.of(final.get("result") or "", tin or None, u.get("output_tokens"),
                         final.get("total_cost_usd"))


@dataclass
class GeminiAgent(Agent):
    """Antigravity CLI (`agy`), which replaced Gemini CLI for personal Google accounts.

    agy -p "<prompt>" --output-format stream-json → step_update events, then a result event
    {"status", "response", "usage", "conversation_id"}. As manager it continues its conversation
    with --conversation <id>. Write mode uses --mode accept-edits in the worktree.
    """
    async def list_models(self):
        try:
            out = await _run([self.binary, "models"], None, 30, config.ROOT)
        except (AgentError, OSError):
            return []
        return [l.split()[0] for l in out.splitlines() if l.strip() and "\t" in l]

    def for_manager(self):
        m = super().for_manager()
        m.persistent, m.name = True, "manager"
        return m

    async def ask(self, prompt, context="", timeout=config.WORKER_TIMEOUT_S, raw=False,
                  progress=None, cwd=None, write=False, test_cmd=None):
        text = prompt if raw else _compose(prompt, context, write=write, test_cmd=test_cmd)
        cmd = [self.binary, "-p", text, "--output-format", "stream-json", "--sandbox"]
        if self.model:
            cmd += ["--model", self.model]
        if write:
            cmd += ["--mode", "accept-edits"]
        elif config.GEMINI_MODE:
            cmd += ["--mode", config.GEMINI_MODE]
        for d in self.add_dirs:
            cmd += ["--add-dir", str(d)]
        if self.persistent and self.session_id:
            cmd += ["--conversation", self.session_id]
        final: dict = {}

        def on_line(line):
            ev = json.loads(line)
            if ev.get("event") == "result":
                final.update(ev.get("result") or {})
            elif ev.get("event") == "step_update":
                s = ev.get("step_update") or {}
                if s.get("state") == "ACTIVE":
                    kind = s.get("step_type", "")
                    tool = s.get("tool_name") or s.get("name") or ""
                    _say(progress, "writing" if kind == "agent_response"
                         else (tool or kind.replace("_", " ")))

        out = await _run(cmd, None, timeout, cwd or config.WORKSPACE, check=False, on_line=on_line)
        if not final:
            raise AgentError("agy: " + _short_error(out))
        if final.get("status") != "SUCCESS":
            raise AgentError(f"agy ({final.get('status')}): {final.get('error') or 'no response'}")
        if self.persistent:
            self.session_id = final.get("conversation_id") or self.session_id
        u = final.get("usage") or {}
        return Result.of(final.get("response") or "", u.get("input_tokens"),
                         (u.get("output_tokens") or 0) + (u.get("thinking_tokens") or 0) or None)

    async def quota(self) -> str | None:
        """`agy usage`: e.g. 'Weekly Limit Remaining 93% (resets 10 Dec)'."""
        try:
            out = await _run([self.binary, "usage"], None, 20, config.ROOT)
        except (AgentError, OSError):
            return None
        for line in out.splitlines():
            parts = [p.strip() for p in line.split("\t") if p.strip()]
            if len(parts) >= 3 and "%" in parts[2]:
                when = parts[3][:10] if len(parts) > 3 else ""
                return f"{parts[1]} {parts[2]}" + (f" (resets {when})" if when else "")
        return None


@dataclass
class CodexAgent(Agent):
    """codex exec. Final message comes from -o; progress and token counts from --json events.
    Read-only sandbox normally, workspace-write (limited to its worktree) in write mode.
    As manager it is stateless: the office resends the transcript each turn."""
    async def list_models(self):
        try:
            with open(os.path.expanduser("~/.codex/models_cache.json")) as f:
                data = json.load(f)
            return [m["slug"] for m in data.get("models", []) if m.get("visibility") == "list"]
        except (OSError, ValueError, KeyError):
            return []

    def for_manager(self):
        m = super().for_manager()
        m.name = "manager"
        return m

    async def ask(self, prompt, context="", timeout=config.WORKER_TIMEOUT_S, raw=False,
                  progress=None, cwd=None, write=False, test_cmd=None):
        fd, path = tempfile.mkstemp(prefix="codex-", suffix=".txt")
        os.close(fd)
        where = cwd or config.WORKSPACE
        usage = {"in": None, "out": None}

        def on_line(line):
            ev = json.loads(line)
            t, item = ev.get("type", ""), ev.get("item") or {}
            if t == "item.started":
                it = item.get("type")
                if it == "command_execution":
                    _say(progress, f"$ {item.get('command', '')}")
                elif it == "file_change":
                    names = [os.path.basename(c.get("path", "")) for c in item.get("changes") or []]
                    _say(progress, "editing " + ", ".join(names))
                elif it == "reasoning":
                    _say(progress, "thinking")
                elif it:
                    _say(progress, it.replace("_", " "))
            elif t == "item.completed" and item.get("type") == "agent_message":
                _say(progress, "writing")
            elif t == "turn.completed" and ev.get("usage"):
                u = ev["usage"]
                usage["in"] = (usage["in"] or 0) + (u.get("input_tokens") or 0)
                usage["out"] = ((usage["out"] or 0) + (u.get("output_tokens") or 0)
                                + (u.get("reasoning_output_tokens") or 0))
        try:
            cmd = [self.binary, "exec", "--json", "--sandbox", "workspace-write" if write else "read-only",
                   "--skip-git-repo-check", "--ephemeral", "-C", str(where), "-o", path]
            if self.model:
                cmd += ["-m", self.model]
            await _run(cmd + ["-"], prompt if raw else _compose(prompt, context, write=write,
                                                                test_cmd=test_cmd),
                       timeout, where, on_line=on_line)
            with open(path, encoding="utf-8", errors="replace") as f:
                last = f.read().strip()
        finally:
            os.unlink(path)
        if not last:
            raise AgentError("codex: finished without a reply")
        return Result.of(last, usage["in"], usage["out"])


@dataclass
class AppleFMAgent(Agent):
    """Apple Foundation Model through Apple's own CLI: `fm respond` (macOS 27, after
    `sudo fm license`). Falls back to bin/fm-ask (tools/fm_ask.swift) where `fm` is missing.

    Models: "system" runs on-device, so this is the one seat allowed to see private notes.
    "pcc" runs on Apple's Private Cloud Compute, which leaves the Mac, so it counts as cloud.
    The context is small (about 4k tokens), so fm can't manage or write, and its context is trimmed."""
    tier: str = "local"
    can_manage: bool = False
    can_write: bool = False
    has_tools: bool = False
    fallback: str = str(config.ROOT / "bin" / "fm-ask")

    @property
    def available(self) -> bool:
        return shutil.which(self.binary) is not None or os.access(self.fallback, os.X_OK)

    def sync_tier(self):
        self.tier = "cloud" if self.model == "pcc" else "local"

    async def version(self):
        return "Apple fm CLI" if shutil.which(self.binary) else "fm-ask (FoundationModels)"

    async def list_models(self):
        return ["system", "pcc"] if shutil.which(self.binary) else ["system"]

    async def ask(self, prompt, context="", timeout=config.WORKER_TIMEOUT_S, raw=False,
                  progress=None, cwd=None, write=False, test_cmd=None):
        text = prompt if raw else _compose(prompt, context, limit=6000)
        _say(progress, "thinking on-device" if self.tier == "local" else "thinking (Private Cloud Compute)")
        if shutil.which(self.binary):
            cmd = [self.binary, "respond", "--no-stream", "-i", config.HOUSE_RULES]
            if self.model:
                cmd += ["-m", self.model]
            out = await _run(cmd, text, timeout, config.ROOT)
            out = re.sub(r"\x1b\[[0-9;]*m", "", out).strip()
            if out.startswith("Error:"):
                raise AgentError("fm: " + out[6:].strip()[:300])
            return Result.of(out)
        out = await _run([self.fallback, "--instructions", config.HOUSE_RULES], text, timeout,
                         config.ROOT, check=False)
        try:
            data = json.loads(out.strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError):
            raise AgentError("fm: " + _short_error(out))
        if data.get("status") != "SUCCESS":
            raise AgentError(f"fm: {data.get('error') or 'no response'}")
        return Result.of(data.get("response") or "")


async def _http_stream(hostport: str, path: str, body: dict | None, timeout: int, on_line=None) -> str:
    """POST (or GET when body is None) to a local HTTP server; each response line goes to on_line.
    HTTP/1.0 so the server streams plain lines and closes. Cancelling closes the socket, which
    makes Ollama stop generating."""
    host, _, port = hostport.partition(":")

    async def go():
        try:
            reader, writer = await asyncio.open_connection(host, int(port or 80), limit=64 * 1024 * 1024)
        except OSError:
            raise AgentError("ollama: not running. Open the Ollama app (or run `ollama serve`).")
        try:
            data = json.dumps(body).encode() if body is not None else b""
            head = (f"{'POST' if body is not None else 'GET'} {path} HTTP/1.0\r\nHost: {hostport}\r\n"
                    f"Content-Type: application/json\r\nContent-Length: {len(data)}\r\n\r\n")
            writer.write(head.encode() + data)
            await writer.drain()
            status = (await reader.readline()).decode(errors="replace")
            while (await reader.readline()) not in (b"\r\n", b"\n", b""):
                pass                                   # skip headers
            chunks = []
            while line := await reader.readline():
                text = line.decode(errors="replace")
                chunks.append(text)
                if on_line and text.strip():
                    on_line(text)
            out = "".join(chunks)
            if " 200 " not in status:
                try:
                    msg = json.loads(out).get("error", out)
                except (json.JSONDecodeError, AttributeError):
                    msg = out
                raise AgentError(f"ollama: {str(msg).strip()[:300]}")
            return out
        finally:
            writer.close()
    try:
        return await asyncio.wait_for(go(), timeout)
    except asyncio.TimeoutError:
        raise AgentError(f"ollama timed out after {timeout}s")


@dataclass
class OllamaAgent(Agent):
    """Local open models through Ollama's own server (localhost:11434): Gemma, Llama, Qwen…

    Runs on this Mac, so it's a local seat that may see private notes, and unlike fm it has a
    real context window (config.OLLAMA_NUM_CTX), so it can sit in the manager seat. Ollama's
    cloud models (names with "cloud") leave the Mac, so picking one makes the seat cloud tier.
    Stateless as manager: the office resends the room each turn. No file tools."""
    tier: str = "local"
    can_write: bool = False
    has_tools: bool = False
    _default: str | None = None

    def sync_tier(self):
        self.tier = "cloud" if "cloud" in (self.model or self._default or "") else "local"

    async def version(self):
        try:
            out = await _http_stream(config.OLLAMA_URL, "/api/version", None, 5)
            return "Ollama " + json.loads(out).get("version", "?")
        except (AgentError, ValueError):
            return "Ollama (not running)"

    async def list_models(self):
        try:
            out = await _http_stream(config.OLLAMA_URL, "/api/tags", None, 10)
        except AgentError:
            return []
        models = json.loads(out).get("models") or []
        chat = [m["name"] for m in models if "embedding" not in (m.get("capabilities") or [])
                and "embed" not in m["name"]]
        return sorted(chat, key=lambda n: (not n.startswith("gemma"), n))

    async def resolve_model(self) -> str:
        if self.model:
            return self.model
        if not self._default:
            names = await self.list_models()
            if not names:
                raise AgentError("ollama: no models installed. Try `ollama pull gemma4`.")
            self._default = config.OLLAMA_MODEL or names[0]
            self.sync_tier()
        return self._default

    def for_manager(self):
        m = super().for_manager()
        m.name = "manager"
        return m

    async def ask(self, prompt, context="", timeout=config.WORKER_TIMEOUT_S, raw=False,
                  progress=None, cwd=None, write=False, test_cmd=None):
        model = await self.resolve_model()
        msgs = [] if raw else [{"role": "system", "content": config.HOUSE_RULES}]
        text = prompt if raw else (("## Context\n" + context + "\n\n") if context else "") + "## Your task\n" + prompt
        msgs.append({"role": "user", "content": text})
        body = {"model": model, "messages": msgs, "stream": True,
                "options": {"num_ctx": config.OLLAMA_NUM_CTX}}
        parts, stats, thought = [], {}, [0]
        _say(progress, f"loading {model}")

        def on_line(line):
            ev = json.loads(line)
            msg = ev.get("message") or {}
            if msg.get("thinking") and not parts:
                thought[0] += 1
                if thought[0] % 40 == 1:
                    _say(progress, f"thinking · {thought[0]} tokens")
            if msg.get("content"):
                parts.append(msg["content"])
                if len(parts) % 25 == 1:
                    _say(progress, f"writing · {len(parts)} tokens")
            if ev.get("error"):
                stats["error"] = ev["error"]
            if ev.get("done"):
                stats.update(ev)
        await _http_stream(config.OLLAMA_URL, "/api/chat", body, timeout, on_line)
        if stats.get("error"):
            raise AgentError(f"ollama: {stats['error']}")
        answer = "".join(parts).strip()
        if not answer:
            raise AgentError(f"ollama: {model} returned nothing")
        return Result.of(answer, stats.get("prompt_eval_count"), stats.get("eval_count"))


ORANGE, BLUE, GREEN, GREY = "\033[38;5;173m", "\033[38;5;75m", "\033[38;5;114m", "\033[38;5;250m"

AGENTS: dict[str, Agent] = {
    "claude": ClaudeAgent("claude", "claude", ORANGE),
    "gemini": GeminiAgent("gemini", "agy", BLUE),
    "gpt": CodexAgent("gpt", "codex", GREEN),
    "ollama": OllamaAgent("ollama", "ollama", "\033[38;5;183m"),
    "fm": AppleFMAgent("fm", "fm", GREY),
}


def make_manager(name: str = "claude") -> Agent:
    base = AGENTS.get(name)
    if base is None or not base.can_manage:
        base = AGENTS["claude"]
    return base.for_manager()
