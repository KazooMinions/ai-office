"""One async wrapper per official CLI, all with the same interface: ask(prompt, context) -> Result.

Only the official CLIs are driven, in headless mode. No tokens are read out of them.
"""
import asyncio
import json
import os
import shutil
import tempfile
from dataclasses import dataclass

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
        raise AgentError(f"{cmd[0]} timed out after {timeout}s")
    except asyncio.CancelledError:   # user pressed Esc: don't leave the CLI running
        proc.kill()
        raise
    if check and proc.returncode != 0:
        raise AgentError(f"{cmd[0]}: " + _short_error((err or out).decode(errors="replace")))
    return out.decode(errors="replace")


def _compose(prompt: str, context: str) -> str:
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

    @property
    def available(self) -> bool:
        return shutil.which(self.binary) is not None

    async def version(self) -> str:
        try:
            out = await _run([self.binary, "--version"], None, 10, config.ROOT)
            return out.strip().splitlines()[0] if out.strip() else "?"
        except (AgentError, OSError):
            return "?"

    async def ask(self, prompt: str, context: str = "", timeout: int = config.WORKER_TIMEOUT_S) -> Result:
        raise NotImplementedError


@dataclass
class ClaudeAgent(Agent):
    """claude -p ... --output-format json. Keeps its session id so later calls --resume it.

    --strict-mcp-config and our own --system-prompt keep each call lean: without them every
    call loads Claude Code's full system prompt and all MCP servers (~85k tokens for "pong").
    """
    tools: str | None = "Read,Glob,Grep,WebSearch,WebFetch"   # None = all, "" = no tools
    session_id: str | None = None
    persist: bool = False          # True: reuse one session across calls (the manager)
    system: str = "You are a member of AI Office, a team of AI agents working for one user."

    async def ask(self, prompt, context="", timeout=config.WORKER_TIMEOUT_S, raw=False):
        cmd = [self.binary, "-p", "--output-format", "json", "--permission-mode", "default",
               "--strict-mcp-config", "--disable-slash-commands",
               "--system-prompt", self.system + "\n\n" + config.HOUSE_RULES]
        if self.tools is not None:
            cmd += ["--tools", self.tools]
        if self.persist and self.session_id:
            cmd += ["--resume", self.session_id]
        text = prompt if raw else _compose(prompt, context)
        # check=False: on failure claude still prints JSON whose "result" says why (e.g. usage limit)
        out = await _run(cmd, text, timeout, config.WORKSPACE, check=False)
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            raise AgentError("claude: " + _short_error(out))
        if data.get("is_error"):
            raise AgentError(f"claude ({self.name}): {data.get('result') or data.get('api_error') or 'error'}")
        if self.persist:
            self.session_id = data.get("session_id", self.session_id)
        u = data.get("usage") or {}
        tin = sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens",
                                          "cache_read_input_tokens"))
        return Result.of(data.get("result") or "", tin or None, u.get("output_tokens"),
                         data.get("total_cost_usd"))


@dataclass
class GeminiAgent(Agent):
    """Antigravity CLI (`agy`), which replaced Gemini CLI for personal Google accounts.

    agy -p "<prompt>" --output-format json  →  {"status": "SUCCESS", "response": ..., "usage": ...}
    Default mode: tool calls that need approval are refused in headless runs.
    """
    async def ask(self, prompt, context="", timeout=config.WORKER_TIMEOUT_S):
        cmd = [self.binary, "-p", _compose(prompt, context), "--output-format", "json", "--sandbox"]
        if config.GEMINI_MODE:
            cmd += ["--mode", config.GEMINI_MODE]
        out = await _run(cmd, None, timeout, config.WORKSPACE, check=False)
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            raise AgentError("agy: " + _short_error(out))
        if data.get("status") != "SUCCESS":
            raise AgentError(f"agy ({data.get('status')}): {data.get('error') or 'no response'}")
        u = data.get("usage") or {}
        return Result.of(data.get("response") or "", u.get("input_tokens"),
                         (u.get("output_tokens") or 0) + (u.get("thinking_tokens") or 0) or None)


@dataclass
class CodexAgent(Agent):
    """codex exec, read-only sandbox. Final message comes from -o; token counts from --json events."""
    async def ask(self, prompt, context="", timeout=config.WORKER_TIMEOUT_S):
        fd, path = tempfile.mkstemp(prefix="codex-", suffix=".txt")
        os.close(fd)
        try:
            cmd = [self.binary, "exec", "--json", "--sandbox", "read-only", "--skip-git-repo-check",
                   "--ephemeral", "-o", path, "-"]
            out = await _run(cmd, _compose(prompt, context), timeout, config.WORKSPACE)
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


ORANGE, BLUE, GREEN = "\033[38;5;173m", "\033[38;5;75m", "\033[38;5;114m"

# Workers. The manager is a separate, persistent Claude session (see make_manager).
AGENTS: dict[str, Agent] = {
    "claude": ClaudeAgent("claude", "claude", ORANGE),
    "gemini": GeminiAgent("gemini", "agy", BLUE),
    "gpt": CodexAgent("gpt", "codex", GREEN),
}


def make_manager() -> ClaudeAgent:
    # No tools: the manager plans and reviews, it never does the work itself.
    return ClaudeAgent("manager", "claude", ORANGE, tools="", persist=True,
                       system="You are the senior manager of AI Office, a team of AI agents "
                              "working for one user. You plan, delegate and review.")
