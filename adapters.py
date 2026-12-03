"""One async wrapper per official CLI, all with the same interface: ask(prompt, context) -> Result.

Only official CLIs (and Apple's own FoundationModels framework) are used. No tokens are read
out of them. Each agent has:
  tier       "cloud" (text leaves the Mac) or "local" (on-device); see privacy.py
  model      which model to ask for (None = the CLI's default)
  for_manager()  a copy set up to sit in the manager seat
"""
import asyncio
import copy
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field

import config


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


async def _run(cmd: list[str], stdin: str | None, timeout: int, cwd, check: bool = True) -> str:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(cwd),
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(
            proc.communicate(stdin.encode() if stdin is not None else None), timeout
        )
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


def _compose(prompt: str, context: str, limit: int | None = None) -> str:
    if limit and len(context) > limit:
        context = "…(cut)…\n" + context[-limit:]
    parts = [config.HOUSE_RULES]
    if context:
        parts.append("## Context\n" + context)
    parts.append("## Your task\n" + prompt)
    return "\n\n".join(parts)


@dataclass
class Agent:
    name: str          # roster name the manager uses
    binary: str
    color: str         # ANSI colour for the plain feed
    tier: str = "cloud"
    model: str | None = None
    can_manage: bool = True
    persistent: bool = False       # set by for_manager() when the CLI can resume a session
    session_id: str | None = None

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
                  raw: bool = False) -> Result:
        raise NotImplementedError


@dataclass
class ClaudeAgent(Agent):
    """claude -p ... --output-format json. As manager it keeps a session and --resumes it.

    --strict-mcp-config and our own --system-prompt keep each call lean: without them every
    call loads Claude Code's full system prompt and all MCP servers (~85k tokens for "pong").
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

    async def ask(self, prompt, context="", timeout=config.WORKER_TIMEOUT_S, raw=False):
        cmd = [self.binary, "-p", "--output-format", "json", "--permission-mode", "default",
               "--strict-mcp-config", "--disable-slash-commands",
               "--system-prompt", self.system + "\n\n" + config.HOUSE_RULES]
        if self.model:
            cmd += ["--model", self.model]
        if self.tools is not None:
            cmd += ["--tools", self.tools]
        if self.deny and self.tools:
            cmd += ["--disallowedTools", *self.deny]
        if self.persistent and self.session_id:
            cmd += ["--resume", self.session_id]
        text = prompt if raw else _compose(prompt, context)
        # check=False: on failure claude still prints JSON whose "result" says why (e.g. usage limit)
        out = await _run(cmd, text, timeout, config.WORKSPACE, check=False)
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            raise AgentError("claude: " + _short_error(out))
        if data.get("is_error"):
            raise AgentError(f"claude: {data.get('result') or data.get('api_error') or 'error'}")
        if self.persistent:
            self.session_id = data.get("session_id", self.session_id)
        u = data.get("usage") or {}
        tin = sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens",
                                          "cache_read_input_tokens"))
        return Result.of(data.get("result") or "", tin or None, u.get("output_tokens"),
                         data.get("total_cost_usd"))


@dataclass
class GeminiAgent(Agent):
    """Antigravity CLI (`agy`), which replaced Gemini CLI for personal Google accounts.

    agy -p "<prompt>" --output-format json  →  {"status", "response", "usage", "conversation_id"}
    As manager it continues its conversation with --conversation <id>.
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

    async def ask(self, prompt, context="", timeout=config.WORKER_TIMEOUT_S, raw=False):
        text = prompt if raw else _compose(prompt, context)
        cmd = [self.binary, "-p", text, "--output-format", "json", "--sandbox"]
        if self.model:
            cmd += ["--model", self.model]
        if config.GEMINI_MODE:
            cmd += ["--mode", config.GEMINI_MODE]
        if self.persistent and self.session_id:
            cmd += ["--conversation", self.session_id]
        out = await _run(cmd, None, timeout, config.WORKSPACE, check=False)
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            raise AgentError("agy: " + _short_error(out))
        if data.get("status") != "SUCCESS":
            raise AgentError(f"agy ({data.get('status')}): {data.get('error') or 'no response'}")
        if self.persistent:
            self.session_id = data.get("conversation_id") or self.session_id
        u = data.get("usage") or {}
        return Result.of(data.get("response") or "", u.get("input_tokens"),
                         (u.get("output_tokens") or 0) + (u.get("thinking_tokens") or 0) or None)


@dataclass
class CodexAgent(Agent):
    """codex exec, read-only sandbox. Final message comes from -o; token counts from --json events.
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

    async def ask(self, prompt, context="", timeout=config.WORKER_TIMEOUT_S, raw=False):
        fd, path = tempfile.mkstemp(prefix="codex-", suffix=".txt")
        os.close(fd)
        try:
            cmd = [self.binary, "exec", "--json", "--sandbox", "read-only", "--skip-git-repo-check",
                   "--ephemeral", "-o", path]
            if self.model:
                cmd += ["-m", self.model]
            out = await _run(cmd + ["-"], prompt if raw else _compose(prompt, context), timeout,
                             config.WORKSPACE)
            with open(path, encoding="utf-8", errors="replace") as f:
                last = f.read().strip()
        finally:
            os.unlink(path)
        tin = tout = None
        for line in out.splitlines():       # JSONL; a turn.completed event carries usage
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("type") == "turn.completed" and ev.get("usage"):
                u = ev["usage"]
                tin = (tin or 0) + (u.get("input_tokens") or 0)
                tout = (tout or 0) + (u.get("output_tokens") or 0) + (u.get("reasoning_output_tokens") or 0)
        if not last:
            raise AgentError("codex: finished without a reply")
        return Result.of(last, tin, tout)


@dataclass
class AppleFMAgent(Agent):
    """Apple Foundation Model through Apple's own CLI: `fm respond` (macOS 27, after
    `sudo fm license`). Falls back to bin/fm-ask (tools/fm_ask.swift) where `fm` is missing.

    Models: "system" runs on-device, so this is the one seat allowed to see private notes.
    "pcc" runs on Apple's Private Cloud Compute, which leaves the Mac, so it counts as cloud.
    The context is small (about 4k tokens), so fm can't manage and its context is trimmed."""
    tier: str = "local"
    can_manage: bool = False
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

    async def ask(self, prompt, context="", timeout=config.WORKER_TIMEOUT_S, raw=False):
        text = prompt if raw else _compose(prompt, context, limit=6000)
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


ORANGE, BLUE, GREEN, GREY = "\033[38;5;173m", "\033[38;5;75m", "\033[38;5;114m", "\033[38;5;250m"

AGENTS: dict[str, Agent] = {
    "claude": ClaudeAgent("claude", "claude", ORANGE),
    "gemini": GeminiAgent("gemini", "agy", BLUE),
    "gpt": CodexAgent("gpt", "codex", GREEN),
    "fm": AppleFMAgent("fm", "fm", GREY),
}


def make_manager(name: str = "claude") -> Agent:
    base = AGENTS.get(name)
    if base is None or not base.can_manage:
        base = AGENTS["claude"]
    return base.for_manager()
