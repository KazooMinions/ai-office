"""Projects, write mode and tests.

A project is the folder the office works in (config.WORKSPACE, changed with /cd). If it has
a `.office.toml`, its settings apply for the session:

    test   = "pytest -q"          # the test command (write mode runs it after every change)
    manager = "claude"            # who sits in the manager seat
    rounds = 3
    mode   = "manager"            # manager | equal | council
    write  = true                 # start in write mode
    notes  = "Use type hints."    # extra instructions for every agent
    link   = [".venv"]            # ignored folders to symlink into worktrees (tests need them)
    [models]
    claude = "sonnet"

AGENTS.md, CLAUDE.md and GEMINI.md in the project root are read too and given to every agent.

Write mode: each worker gets its own git worktree (a private checkout of HEAD) under
config.WORKTREES_DIR, edits files there, and the office turns what it did into a diff.
Nothing touches your working tree until you /apply a change.
"""
import asyncio
import os
import shutil
import subprocess
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import config

BRIEF_FILES = ("AGENTS.md", "CLAUDE.md", "GEMINI.md")
BRIEF_CHARS = 6000


def git(cwd, *args, check=False, input: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          check=check, input=input)


def git_root(path: Path) -> Path | None:
    r = git(path, "rev-parse", "--show-toplevel")
    return Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None


@dataclass
class Project:
    root: Path
    settings: dict = field(default_factory=dict)
    brief: str = ""                  # AGENTS.md / CLAUDE.md / GEMINI.md + notes
    error: str = ""                  # .office.toml that failed to parse

    @property
    def is_git(self) -> bool:
        return git_root(self.root) is not None

    @property
    def name(self) -> str:
        return self.root.name

    @property
    def test_cmd(self) -> str | None:
        return self.settings.get("test") or None

    def branch(self) -> str:
        r = git(self.root, "rev-parse", "--abbrev-ref", "HEAD")
        return r.stdout.strip() if r.returncode == 0 else ""

    def dirty(self) -> list[str]:
        r = git(self.root, "status", "--porcelain")
        return [l[3:] for l in r.stdout.splitlines()] if r.returncode == 0 else []


def load(path) -> Project:
    path = Path(path).expanduser().resolve()
    root = git_root(path) or path
    p = Project(root)
    f = root / ".office.toml"
    if f.is_file():
        try:
            p.settings = tomllib.loads(f.read_text(encoding="utf-8"))
        except (tomllib.TOMLDecodeError, OSError) as e:
            p.error = f".office.toml: {e}"
    parts = []
    for name in BRIEF_FILES:
        b = root / name
        if b.is_file():
            text = b.read_text(encoding="utf-8", errors="ignore").strip()
            if len(text) > BRIEF_CHARS:
                text = text[:BRIEF_CHARS] + "\n…(cut)"
            parts.append(f"### {name}\n{text}")
    if p.settings.get("notes"):
        parts.append(f"### Notes from .office.toml\n{p.settings['notes']}")
    p.brief = "\n\n".join(parts)
    return p


# ---------------- write mode: worktrees ----------------

@dataclass
class Change:
    agent: str
    path: Path                       # the worktree
    diff: str = ""
    files: list = field(default_factory=list)
    plus: int = 0
    minus: int = 0
    tests: str = ""                  # "", "passed", "failed", "error"
    test_tail: str = ""
    diff_file: Path | None = None

    @property
    def stat(self) -> str:
        if not self.files:
            return "no changes"
        t = {"passed": " · tests ✓", "failed": " · tests ✗", "error": " · tests didn't run"}.get(self.tests, "")
        return f"{len(self.files)} file{'s' * (len(self.files) != 1)} · +{self.plus} −{self.minus}{t}"


class Bench:
    """The worktrees for one project. pending holds changes not yet applied or rejected."""

    def __init__(self, project: Project):
        self.project = project
        self.pending: dict[str, Change] = {}

    def _dir(self, agent: str) -> Path:
        tag = time.strftime("%Y%m%d-%H%M%S")
        return config.WORKTREES_DIR / f"{self.project.name}-{tag}-{agent}"

    def open(self, agent: str) -> Path:
        """A fresh worktree at HEAD for agent (reused across rounds of one request)."""
        if agent in self.pending and self.pending[agent].path.exists():
            return self.pending[agent].path
        config.WORKTREES_DIR.mkdir(parents=True, exist_ok=True)
        path = self._dir(agent)
        r = git(self.project.root, "worktree", "add", "--detach", str(path), "HEAD")
        if r.returncode != 0:
            raise RuntimeError(f"git worktree add failed: {r.stderr.strip()[:300]}")
        links = self.project.settings.get("link", config.LINK_INTO_WORKTREES)
        for name in links:
            src = self.project.root / name
            if src.exists() and not (path / name).exists():
                (path / name).symlink_to(src)
        self.pending[agent] = Change(agent, path)
        return path

    def _links(self) -> list[str]:
        return list(self.project.settings.get("link", config.LINK_INTO_WORKTREES))

    def collect(self, agent: str) -> Change:
        """Turn whatever the agent changed in its worktree into a diff against HEAD."""
        ch = self.pending[agent]
        exclude = [f":(exclude){n}" for n in self._links()]
        git(ch.path, "add", "-A", "--", ".", *exclude)
        r = git(ch.path, "diff", "--cached", "--binary", "HEAD")
        ch.diff = r.stdout
        stat = git(ch.path, "diff", "--cached", "--numstat", "HEAD").stdout
        ch.files, ch.plus, ch.minus = [], 0, 0
        for line in stat.splitlines():
            a, d, name = (line.split("\t") + ["", "", ""])[:3]
            ch.files.append(name)
            ch.plus += int(a) if a.isdigit() else 0
            ch.minus += int(d) if d.isdigit() else 0
        return ch

    def apply(self, agent: str) -> str:
        """Apply agent's diff to the user's working tree. Returns a message; raises on failure."""
        ch = self.pending.get(agent)
        if not ch:
            raise RuntimeError(f"No pending change from {agent}.")
        if not ch.diff.strip():
            raise RuntimeError(f"{agent}'s change is empty.")
        r = git(self.project.root, "apply", "--3way", "--whitespace=nowarn", "-", input=ch.diff)
        if r.returncode != 0:
            raise RuntimeError("git apply failed (your files changed since?):\n" + (r.stderr or r.stdout)[-800:])
        self.discard(agent)
        return f"Applied {agent}'s change to {self.project.root}: {', '.join(ch.files)}. Not committed."

    def discard(self, agent: str | None = None) -> list[str]:
        names = [agent] if agent else list(self.pending)
        for n in names:
            ch = self.pending.pop(n, None)
            if ch:
                git(self.project.root, "worktree", "remove", "--force", str(ch.path))
                if ch.path.exists():
                    shutil.rmtree(ch.path, ignore_errors=True)
        git(self.project.root, "worktree", "prune")
        return names


# ---------------- tests ----------------

def _sandbox_profile(cwd: Path) -> str:
    home = str(Path.home())
    allowed = [str(cwd), str(Path(cwd).resolve()), "/private/tmp", "/private/var/folders",
               f"{home}/Library/Caches", f"{home}/.cache", "/dev"]
    subs = " ".join(f'(subpath "{p}")' for p in allowed)
    return f"""(version 1)
(allow default)
(deny network*)
(allow network* (remote ip "localhost:*"))
(allow network* (remote unix-socket))
(deny file-write*)
(allow file-write* {subs})"""


async def run_tests(cmd: str, cwd: Path, timeout: int | None = None) -> tuple[str, str, float]:
    """-> (status, tail of output, seconds). status: passed | failed | error.
    Agent-written code runs here, so by default it runs under sandbox-exec: no network
    except localhost, and writes only inside cwd and temp/cache folders."""
    timeout = timeout or config.TEST_TIMEOUT_S
    argv = ["/bin/zsh", "-c", cmd]
    if config.TEST_SANDBOX and shutil.which("sandbox-exec"):
        argv = ["sandbox-exec", "-p", _sandbox_profile(cwd)] + argv
    t0 = time.time()
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "CI": "1"}
    try:
        proc = await asyncio.create_subprocess_exec(*argv, cwd=str(cwd), env=env,
                                                    stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.STDOUT)
    except OSError as e:
        return "error", str(e), 0.0
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return "failed", f"timed out after {timeout}s", time.time() - t0
    except asyncio.CancelledError:
        proc.kill()
        raise
    text = out.decode(errors="replace")
    tail = "\n".join(text.rstrip().splitlines()[-60:])
    return ("passed" if proc.returncode == 0 else "failed"), tail, time.time() - t0
