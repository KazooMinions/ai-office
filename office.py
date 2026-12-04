#!/usr/bin/env python3
"""AI Office: you + a manager + Claude/Gemini/GPT/fm staff in one room.

    office                      the dashboard (tui.py)
    office --plain              this file's plain terminal version
    office -p "prompt" [--json] [--agent gpt] [--quick|--team] [--write] [--cwd DIR]
                                one request, answer on stdout (for scripts and CI)
    office doctor               check the CLIs, logins and settings
    office mcp                  run as an MCP server so other tools can use the office

Type a prompt and the manager plans, delegates, reviews and reports back.
  @gemini <msg>   ask one agent directly (also @claude, @gpt, @fm)
  /help           list commands (they live in commands.py)
"""
import argparse
import asyncio
import hashlib
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import config
import project
import state as st
import adapters
from adapters import AGENTS, AgentError, make_manager
from attach import Attached
from privacy import Privacy
from room import Room, render

RESET, BOLD, DIM, GREY, RED = "\033[0m", "\033[1m", "\033[2m", "\033[38;5;245m", "\033[38;5;203m"
COLORS = {"you": BOLD, "manager": "\033[1;38;5;173m", "system": GREY,
          **{n: a.color for n, a in AGENTS.items()}}


def show(speaker: str, text: str, kind: str = ""):
    label = speaker + (f" · {kind}" if kind else "")
    if kind == "error":
        text = f"{RED}{text}{RESET}"
    elif kind.startswith("round"):              # worker results: only the manager writes to you
        lines = str(text).splitlines()
        if len(lines) > 4:
            text = "\n".join(lines[:4]) + f"\n{GREY}… {len(lines) - 4} more lines (in the room){RESET}"
    print(f"\n{COLORS.get(speaker, '')}▌{label}{RESET}\n{text}", flush=True)


def status(text: str):
    print(f"{DIM}  … {text}{RESET}", flush=True)


class ConsoleSink:
    """Where Office sends its output. The dashboard (tui.py) supplies its own sink."""
    def show(self, speaker, text, kind=""): show(speaker, text, kind)
    def status(self, text): status(text)
    def agent(self, name, state, detail=""): pass   # idle | working | done | error
    def output(self, path, agent, lines): print(f"{GREY}  saved {path} ({lines} lines){RESET}")
    def refresh(self): pass                          # roster / manager seat changed


class QuietSink:
    """Collects output instead of printing it: headless runs and the MCP server."""
    def __init__(self, echo_status: bool = False):
        self.msgs, self.files, self.echo = [], [], echo_status
    def show(self, speaker, text, kind=""): self.msgs.append((speaker, kind, str(text)))
    def status(self, text):
        if self.echo:
            print(f"… {text}", file=sys.stderr, flush=True)
    def agent(self, name, state, detail=""): pass
    def output(self, path, agent, lines): self.files.append(str(path))
    def refresh(self): pass


# ---------- minutes (memory between sessions) ----------

def load_minutes() -> str:
    d = config.VAULT_DIR
    if not d.is_dir():
        return ""
    files = sorted(d.glob("*AI Office minutes.md"))[-config.MINUTES_TO_LOAD:]
    return "\n\n---\n\n".join(f"### {f.stem}\n{f.read_text(encoding='utf-8')}" for f in files)


def save_minutes(text: str, prompts: int) -> Path:
    d = config.VAULT_DIR
    d.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    path = d / f"{now:%Y-%m-%d %H%M} AI Office minutes.md"
    front = (f"---\ntype: ai-office-minutes\ndate: {now:%Y-%m-%d}\n"
             f"prompts: {prompts}\ntags: [ai-office]\n---\n\n")
    path.write_text(front + text.strip() + "\n", encoding="utf-8")
    return path


# ---------- manager ----------

PLAN_FORMAT = """\
Reply with ONE JSON object and nothing else, in one of two shapes.

Delegate a round:
{"done": false, "note": "<one line for the user: what this round is for>",
 "tasks": {"<worker>": "<task>", ...}}

Finish:
{"done": true, "final": "<your answer to the user, markdown>"}

Workers do NOT see the room. Each one sees only the user's prompt and its task, so put
everything it needs in the task. To hand a worker the latest result of other workers, use
{"task": "<task>", "see": ["gemini", ...]} as the value instead of a plain string.
Give a task only to workers that will add something; leave the rest out.
Keep each task short: under 80 words, saying what to do and what shape of answer to return.
If the request is simple enough to answer yourself, finish straight away.

Your "final" is the ONLY message the user reads; worker results are folded away. Long code and
documents from workers are saved to files automatically: refer to them by filename, give a
short summary and how to use them. Never paste a worker's code or document again.
Private notes may only go to local agents (tier: local). Never give them to cloud agents."""

WRITE_NOTE = """\
WRITE MODE is on. Workers that can write (claude, gemini, gpt) edit files in their own git
worktree, a private copy of the project; the office reports each one's diff and test result
back to you. Give each coding task to ONE worker, unless competing versions would help. In your
final, say which change the user should apply and why, and add "apply": "<worker>" to the JSON.
Don't paste diffs or code: the user reads them with /diff."""

REVIEW_PROMPT = """\
Review this change as a senior engineer. Look for correctness bugs, security problems, missed
edge cases and missing tests. List findings most severe first, each with file:line, what is
wrong, and a concrete input or situation that breaks it. If you find nothing real, say
"No issues found". Don't rewrite the code; a one-line suggested fix per finding is fine."""

# In auto mode, prompts with these words go to the team; other short prompts get a quick answer.
TEAM_WORDS = re.compile(
    r"\b(build|write|create|implement|code|program|script|fix|debug|refactor|research|compare|"
    r"review|analy[sz]e|plan|essay|summari[sz]e|draft|design|tests?|translate|investigate|"
    r"step[- ]by[- ]step|in detail|thorough)\b", re.I)


MODES = ("manager", "equal", "council")


def parse_mode(m: str | None) -> tuple[str, str]:
    """-> (mode, route). The old names auto/quick/team are manager mode with a routing choice."""
    m = (m or "").lower()
    if m in MODES:
        return m, "auto"
    if m in ("auto", "quick", "team"):
        return "manager", m
    return "manager", "auto"


CHAT_NOTE = """The user is talking to you directly (@{name}){others}. This is a chat: reply as yourself,
conversationally, short unless they ask for depth. The room's earlier conversation is in the context."""

EQUAL_NOTE = """EQUAL mode: there is no manager. Every seat ({names}) answers the user's request on its own,
and the user reads every answer side by side. Give your own complete answer; don't defer to the others."""

COUNCIL_OPINION = """COUNCIL mode: you sit on a council of AI models ({names}) deciding how to handle the
user's request below. Don't do the work yet. In under 150 words, give your view of the best strategy:
the approach, the key steps, the main risk, and anything the others are likely to miss.

The request:
{request}"""

COUNCIL_VOTE = """The council's strategies for the user's request are below. You are {me}. Vote for the
strategy most likely to give the user the best result. You may vote for: {choices}.
Reply with exactly one line:
VOTE: <one of those names> - <reason, under 20 words>

The request:
{request}

{opinions}"""

COUNCIL_WORK = """The council has decided. It chose {winner}'s strategy:

{strategy}

Now do the work: answer the user's request in full, following that strategy. Every seat ({names}) does
this on its own and the user reads every answer."""


def staff_lines(roster: list[str]) -> str:
    return "\n".join(f"- {n} (tier: {AGENTS[n].tier}): {adapters.strengths(n)}" for n in roster)


def manager_intro(roster: list[str]) -> str:
    lines = staff_lines(roster)
    prior = load_minutes()
    return f"""You are the senior manager of an AI office. The user posts requests in a shared room.
You split each request into tasks, delegate them to workers, review what comes back, and
either run another round or post a final synthesis. You never do the heavy work yourself:
long reading goes to gemini, and you work from the workers' summaries.

{config.HOUSE_RULES}

Workers available now:
{lines}

There is a round cap per request; each instruction states it.

{PLAN_FORMAT}

Minutes from earlier sessions (your memory; may be empty):
{prior or "(none)"}"""


def parse_json(text: str) -> dict | None:
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    candidates = [m.group(1)] if m else []
    if "{" in text:
        candidates.append(text[text.index("{"): text.rindex("}") + 1])
    for c in candidates:
        try:
            obj = json.loads(c)
            if isinstance(obj, dict) and "done" in obj:
                return obj
        except json.JSONDecodeError:
            pass
    return None


class Office:
    def __init__(self, sink=None):
        self.out = sink or ConsoleSink()
        self.room = Room()
        self.state = st.load()
        self.first_run = not config.STATE_PATH.exists()
        self.privacy = Privacy()
        self.staff_errors = []
        for spec in self.state.get("staff") or []:         # staff added with + / /staff add
            try:
                adapters.register(spec)
            except AgentError as e:
                self.staff_errors.append(f"{spec.get('name')}: {e}")
        self._apply_saved_models()
        AGENTS["claude"].deny = self.privacy.deny_rules()
        self.roster = [n for n, a in AGENTS.items() if a.available]
        self.manager_name = self.state["manager"]
        if self.manager_name not in self.roster or not AGENTS[self.manager_name].can_manage:
            self.manager_name = "claude"
        self.manager = make_manager(self.manager_name)
        self.seen = 0            # last room message id the manager has been shown
        self.prompts = 0
        self.max_rounds = config.MAX_ROUNDS
        self.mode, self.route_pref = parse_mode(self.state.get("mode") or config.MODE)
        if self.state.get("mode") in MODES:         # an old-style "team"/"quick" carries its own routing
            self.route_pref = self.state.get("route", self.route_pref)
        self.busy = False        # True while a request, @mention or model-calling command runs
        self.request_id = None   # messages.id of the latest request, for /tasks
        self.request_private = False   # the current request quotes private notes (local manager only)
        self.write = False       # write mode: workers edit files in git worktrees
        self.bench: project.Bench | None = None
        self.suggested = None    # the change the manager suggested applying
        self.last_applied = None
        self.told_project = None
        self.told_roster: tuple = ()
        ws = Path(self.state.get("workspace") or config.WORKSPACE).expanduser()
        self.project = project.load(ws if ws.is_dir() else config.WORKSPACE)
        self._use_project(self.project)

    def _apply_saved_models(self):
        for name, model in self.state["models"].items():
            if name in AGENTS:
                AGENTS[name].model = model or None
        self._sync_tiers()

    @staticmethod
    def _sync_tiers():
        """fm on pcc and Ollama cloud models leave the Mac: they count as cloud."""
        for a in AGENTS.values():
            if hasattr(a, "sync_tier"):
                a.sync_tier()

    async def call(self, who: str, purpose: str, agent, *args, **kw):
        """Every CLI call goes through here so /usage can meter it."""
        t0 = time.time()
        blocked = self.privacy.check(agent, "\n".join(a for a in args if isinstance(a, str)))
        if blocked:
            self.room.record_call(who, purpose, 0, False, error=blocked)
            raise AgentError(blocked)
        try:
            r = await agent.ask(*args, **kw)
        except AgentError as e:
            self.room.record_call(who, purpose, time.time() - t0, False, error=str(e))
            if agent.model and "model" in str(e).lower():
                bad = self.state["unavailable"].setdefault(agent.name if who != "manager"
                                                           else self.manager_name, [])
                if agent.model not in bad:
                    bad.append(agent.model)
                    st.save(self.state)
                    self.out.refresh()
            raise
        self.room.record_call(who, purpose, time.time() - t0, True, getattr(r, "in_tokens", None),
                              getattr(r, "out_tokens", None), getattr(r, "cost_usd", None))
        return r

    def _progress(self, name: str):
        return lambda text: self.out.agent(name, "working", text)

    # ---- seats and models ----
    def set_manager(self, name: str, save: bool = True) -> str | None:
        """Put another agent in the manager seat. Returns an error message, or None."""
        if name not in AGENTS:
            return f"No agent called {name}."
        if name not in self.roster:
            return f"{name} isn't installed."
        if not AGENTS[name].can_manage:
            return f"{name} can't manage: its context window is too small."
        if self.busy:
            return "Can't change managers mid-request. Esc stops it."
        self.manager_name = name
        self.manager = make_manager(name)
        self.seen = 0                         # the new manager gets the whole room once
        self.told_project = None
        if save:
            self.state["manager"] = name
            st.save(self.state)
        self.room.post("system", "note", f"{name} is now the manager.")
        self.out.refresh()
        return None

    def set_model(self, name: str, model: str | None):
        AGENTS[name].model = model or None
        self._sync_tiers()
        if name == self.manager_name:
            self.manager.model = model or None
            if hasattr(self.manager, "sync_tier"):
                self.manager.sync_tier()
        self.state["models"][name] = model or None
        st.save(self.state)
        self.out.refresh()

    def set_mode(self, mode: str):
        """manager | equal | council (auto/quick/team still work: manager mode, routed that way)."""
        self.mode, self.route_pref = parse_mode(mode)
        self.state["mode"], self.state["route"] = self.mode, self.route_pref
        st.save(self.state)
        self.out.refresh()

    def add_staff(self, spec: dict, api_key: str | None = None) -> str | None:
        """Add a seat (from + in the dashboard, or /staff add). Returns an error message, or None.
        An API key goes to the macOS Keychain; only the word "keychain" is saved in state.json."""
        spec = {k: v for k, v in spec.items() if v not in (None, "")}
        err = adapters.check_name(spec.get("name", ""))
        if err:
            return err
        try:
            adapters.build(spec)                        # validate before touching the Keychain
            if api_key:
                adapters.keychain_set(spec["name"], api_key)
                spec["key"] = "keychain"
            a = adapters.register(spec)
        except AgentError as e:
            return str(e)
        spec["color"] = a.hue
        self.state.setdefault("staff", []).append(spec)
        if a.model:
            self.state["models"][a.name] = a.model
        st.save(self.state)
        if a.available:
            self.roster.append(a.name)
        self.room.post("system", "note", f"{a.name} joined the staff ({spec['kind']}, {a.tier}).")
        self.out.refresh()
        return None

    def remove_staff(self, name: str) -> str | None:
        if name not in AGENTS:
            return f"No agent called {name}."
        if self.busy:
            return "Can't change the staff mid-request. Esc stops it."
        try:
            adapters.unregister(name)
        except AgentError as e:
            return str(e)
        self.state["staff"] = [s for s in self.state.get("staff") or [] if s.get("name") != name]
        for key in ("models", "unavailable", "model_lists"):
            self.state[key].pop(name, None)
        if name in self.roster:
            self.roster.remove(name)
        if self.manager_name == name:
            self.manager_name, self.manager = "claude", make_manager("claude")
            self.state["manager"], self.seen = "claude", 0
        st.save(self.state)
        self.room.post("system", "note", f"{name} left the staff.")
        self.out.refresh()
        return None

    async def model_options(self, name: str) -> list[str]:
        cached = self.state["model_lists"].get(name)
        if cached:
            return cached
        opts = await AGENTS[name].list_models()
        if opts:
            self.state["model_lists"][name] = opts
            st.save(self.state)
        return opts

    # ---- projects ----
    def _use_project(self, p: project.Project):
        config.WORKSPACE = p.root
        self.project = p
        self.bench = project.Bench(p) if p.is_git else None
        self._apply_saved_models()
        s = p.settings
        for name, model in (s.get("models") or {}).items():
            if name in AGENTS:
                AGENTS[name].model = model or None
                if name == self.manager_name:
                    self.manager.model = model or None
        self._sync_tiers()
        if s.get("manager") in self.roster and AGENTS[s["manager"]].can_manage \
                and s["manager"] != self.manager_name:
            self.manager_name = s["manager"]         # for this project only: not saved
            self.manager = make_manager(self.manager_name)
            self.seen = 0
        if isinstance(s.get("rounds"), int) and 1 <= s["rounds"] <= 10:
            self.max_rounds = s["rounds"]
        if s.get("mode") in (*MODES, "auto", "quick", "team"):
            self.mode, self.route_pref = parse_mode(s["mode"])
        self.write = bool(s.get("write")) and self.bench is not None
        self.told_project = None

    def set_project(self, path) -> str | None:
        """/cd: work in another folder. Returns an error message, or None."""
        path = Path(path).expanduser()
        if not path.is_dir():
            return f"No folder {path}."
        if self.bench and self.bench.pending:
            return (f"Unapplied changes from {', '.join(self.bench.pending)}. "
                    "/apply or /reject them first.")
        self._use_project(project.load(path))
        self.state["workspace"] = str(self.project.root)
        st.save(self.state)
        self.room.post("system", "note", f"Working in {self.project.root}.")
        self.out.refresh()
        return None

    @property
    def test_cmd(self) -> str | None:
        return self.project.test_cmd

    def project_context(self) -> str:
        p = self.project
        head = f"Project folder: {p.root}" + (f" (git branch {p.branch()})" if p.is_git else "")
        return head + (f"\n\nProject instructions:\n{p.brief}" if p.brief else "")

    def set_write(self, on: bool) -> str | None:
        if on and not self.bench:
            return f"Write mode needs a git repository; {self.project.root} isn't one. /cd into a project."
        if not on and self.bench and self.bench.pending:
            return "Pending changes first: /apply or /reject them."
        self.write = on
        self.room.post("system", "note", f"write mode {'on' if on else 'off'}")
        self.out.refresh()
        return None

    # ---- outputs: long code blocks become files, the feed shows a pointer ----
    FENCE = re.compile(r"```([\w+.#-]*)[^\n]*\n(.*?)```", re.S)
    EXT = {"python": "py", "py": "py", "javascript": "js", "js": "js", "typescript": "ts", "ts": "ts",
           "html": "html", "css": "css", "json": "json", "bash": "sh", "sh": "sh", "zsh": "sh",
           "swift": "swift", "markdown": "md", "md": "md", "c": "c", "cpp": "cpp", "c++": "cpp",
           "java": "java", "rust": "rs", "go": "go", "sql": "sql", "yaml": "yml", "toml": "toml"}

    def session_dir(self) -> Path:
        return config.OUTPUTS_DIR / f"session-{self.room.session_id}"

    def extract_outputs(self, agent: str, text: str, save_new: bool = True) -> tuple[str, list[str]]:
        files = []

        def save(m):
            body = m.group(2)
            n = body.count("\n") + 1
            if n < config.OUTPUT_MIN_LINES:
                return m.group(0)
            sha = hashlib.sha1(body.strip().encode()).hexdigest()[:12]
            known = self.room.output_by_sha(sha)
            if known:                          # the manager repeating a worker's file
                path = Path(known["path"])
            elif not save_new:
                return f"📄 code block · {n} lines"
            else:
                before = text[max(0, m.start() - 200): m.start()]
                names = re.findall(r"[\w-]+\.(?:py|js|ts|html|css|json|sh|swift|md|c|cpp|java|rs|go|"
                                   r"sql|yml|yaml|toml|txt)\b", before)
                ext = self.EXT.get(m.group(1).lower(), "txt")
                fname = names[-1] if names else f"{agent}-{len(self.room.outputs()) + 1}.{ext}"
                folder = self.session_dir()
                folder.mkdir(parents=True, exist_ok=True)
                path = folder / fname
                if path.exists():
                    path = folder / f"{path.stem}-{sha[:6]}{path.suffix}"
                path.write_text(body, encoding="utf-8")
                self.room.add_output(agent, path, n, sha)
                self.out.output(path, agent, n)
            files.append(path.name)
            return f"📄 **{path.name}** · {n} lines · saved to Outputs"
        return self.FENCE.sub(save, text), files

    async def ask_manager(self, instruction: str, purpose: str = "plan") -> dict:
        extra = []
        if self.told_project != str(self.project.root) or not self.manager.persistent:
            extra.append("## Project\n" + self.project_context())
            self.told_project = str(self.project.root)
        if self.manager.persistent and self.manager.session_id and tuple(self.roster) != self.told_roster:
            extra.append("## Staff changed. Workers available now:\n" + staff_lines(self.roster))
        self.told_roster = tuple(self.roster)
        if self.write:
            extra.append(WRITE_NOTE + (f"\nTest command: `{self.test_cmd}` (the office runs it on every "
                                       f"change and sends failures back to the worker)." if self.test_cmd
                                       else "\nNo test command is set."))
        if self.manager.persistent:
            new = render(self.room.since(self.seen), show_private=self.manager.tier == "local")
            head = manager_intro(self.roster) + "\n\n" if self.manager.session_id is None else ""
        else:                                  # stateless CLI: resend the room every turn
            new = render(self.room.since(0), 40_000, show_private=self.manager.tier == "local")
            head = manager_intro(self.roster) + "\n\n"
        self.seen = self.room.last_id()
        text = (f"{head}" + "".join(e + "\n\n" for e in extra) + f"## New in the room\n{new}\n\n"
                f"## Now\n{instruction}\n(Round cap for this request: {self.max_rounds}.)")
        self.out.status("manager thinking")
        self.out.agent("manager", "working", "thinking")
        try:
            try:
                reply = await self.call("manager", purpose, self.manager, text, raw=True,
                                        timeout=config.MANAGER_TIMEOUT_S, progress=self._progress("manager"))
            except AgentError as e:
                if not (self.manager.session_id and "conversation" in str(e).lower()):
                    raise
                # a resumed session the CLI no longer has (e.g. made in another folder): start fresh
                self.manager.session_id, self.seen, self.told_project = None, 0, None
                return await self.ask_manager(instruction, purpose)
            plan = parse_json(reply)
            if plan is None:
                self.out.status("manager reply was not JSON, asking again")
                reply = await self.call("manager", purpose, self.manager,
                                        "That was not valid JSON. Send the same answer as ONE JSON "
                                        "object only.", raw=True, timeout=config.MANAGER_TIMEOUT_S)
                plan = parse_json(reply) or {"done": True, "final": reply}
        except AgentError as e:
            self.out.agent("manager", "error", str(e))
            raise
        self.room.save_manager(self.manager_name, self.manager.session_id, str(self.project.root))
        self.out.agent("manager", "idle")
        return plan

    # ---- doing work ----
    async def work(self, name: str, purpose: str, task: str, ctx: str, write: bool):
        """One agent call; in write mode in its worktree, then diff + tests (+ fix rounds)."""
        kw = {"progress": self._progress(name)}
        if write:
            kw.update(cwd=self.bench.open(name), write=True, test_cmd=self.test_cmd)
        out = await self.call(name, purpose, AGENTS[name], task, ctx, **kw)
        if not write:
            return out, None
        ch = self.bench.collect(name)
        if self.test_cmd and ch.files:
            for attempt in range(config.FIX_ATTEMPTS + 1):
                self.out.agent(name, "working", "running tests" + (f" (after fix {attempt})" if attempt else ""))
                ch.tests, ch.test_tail, _ = await project.run_tests(self.test_cmd, ch.path)
                if ch.tests == "passed" or attempt == config.FIX_ATTEMPTS:
                    break
                self.room.post("system", "note", f"tests failed in {name}'s version; sent back to fix "
                                                 f"({attempt + 1}/{config.FIX_ATTEMPTS})")
                self.out.status(f"{name}: tests failed, fixing ({attempt + 1}/{config.FIX_ATTEMPTS})")
                fix = (f"The tests fail in your working folder. Fix the code so `{self.test_cmd}` passes. "
                       f"Don't weaken or delete tests.\n\nYour task was: {task}\n\n"
                       f"Test output (end):\n{ch.test_tail[-3000:]}")
                out = await self.call(name, "fix", AGENTS[name], fix, ctx, **kw)
                ch = self.bench.collect(name)
        if ch.diff:
            folder = self.session_dir() / "changes"
            folder.mkdir(parents=True, exist_ok=True)
            ch.diff_file = folder / f"{name}-{self.request_id}.diff"
            ch.diff_file.write_text(ch.diff, encoding="utf-8")
            sha = hashlib.sha1(ch.diff.encode()).hexdigest()[:12]
            self.room.add_output(name, ch.diff_file, ch.plus + ch.minus, sha)
            self.out.output(ch.diff_file, name, ch.plus + ch.minus)
        return out, ch

    def _change_note(self, ch) -> str:
        if ch is None:
            return ""
        note = f"\n\n---\n**changes:** {ch.stat}" + (f"\nfiles: {', '.join(ch.files)}" if ch.files else "")
        if ch.tests == "failed":
            note += f"\n\ntest output (end):\n```\n{ch.test_tail[-1500:]}\n```"
        return note

    async def run_worker(self, name: str, spec, prompt: str, rnd: int, latest: dict, write: bool = False):
        task, see = (spec, []) if isinstance(spec, str) else (spec.get("task", ""), spec.get("see", []))
        ctx = [self.project_context(), f"The user's request:\n{prompt}"]
        ctx += [f"Latest result from {s}:\n{latest[s]}" for s in see if s in latest]
        t0 = time.time()
        tid = self.room.add_task(self.request_id, rnd, name, task)
        self.out.agent(name, "working", task)
        try:
            out, ch = await self.work(name, "task", task, "\n\n".join(ctx), write)
            body = out + self._change_note(ch)
            mid = self.room.post(name, "result", body, rnd, private=self.request_private)
            if ch and ch.diff:
                cap = ch.diff if len(ch.diff) <= 15_000 else ch.diff[:15_000] + "\n…(diff cut)"
                self.room.post(name, "diff", cap, rnd)
            self.room.finish_task(tid, "done", mid)
            shown, files = self.extract_outputs(name, body)
            self.out.show(name, shown, f"round {rnd} · {time.time() - t0:.0f}s"
                          + (f" · {ch.stat}" if ch else f" · {', '.join(files)}" if files else ""))
            self.out.agent(name, "done", f"round {rnd} · {time.time() - t0:.0f}s"
                           + (f" · {ch.stat}" if ch else ""))
            latest[name] = body
        except (AgentError, RuntimeError) as e:
            mid = self.room.post(name, "error", str(e), rnd)
            self.room.finish_task(tid, "error", mid)
            self.out.show(name, str(e), "error")
            self.out.agent(name, "error", str(e))
        except asyncio.CancelledError:
            self.room.finish_task(tid, "stopped")
            raise

    def is_private(self, text: str) -> set[str]:
        return self.privacy.leaks(text) if self.privacy.enabled else set()

    def route(self, prompt: str, att: Attached | None = None) -> str:
        """quick (one model answers) or team (manager plans and delegates)."""
        if self.write:
            return "team"
        if self.route_pref in ("quick", "team"):
            return self.route_pref
        if att and att.files:
            return "team"
        if len(prompt) > config.QUICK_MAX_CHARS or "\n" in prompt.strip() or TEAM_WORDS.search(prompt):
            return "team"
        return "quick"

    def _write_blocked(self) -> str | None:
        if not self.bench:
            return "Write mode needs a git repository. /cd into one, or /write off."
        if self.bench.pending:
            return (f"Unapplied changes from {', '.join(self.bench.pending)}: /diff to read, "
                    "/apply <agent> or /reject first.")
        return None

    def _for_agent(self, name: str, att: Attached) -> str:
        """The prompt as this agent should get it: agents without file tools get attachment text."""
        a = AGENTS[name]
        if a.has_tools:
            return att.prompt
        return att.inline if name == "fm" else att.full

    def _set_attachment_dirs(self, att: Attached | None):
        """Give every agent (and the manager) read access to this request's attachments, and
        its pictures for the models that take images directly."""
        for a in [*AGENTS.values(), self.manager]:
            a.add_dirs = list(att.dirs) if att else []
            a.images = [str(p) for p in att.images] if att else []

    async def handle(self, prompt: str, att: Attached | None = None):
        att = att or Attached(prompt, prompt, prompt)
        hits = self.is_private(att.prompt) | (att.private if self.privacy.enabled else set())
        if self.mode in ("equal", "council"):
            return await self.together(prompt, att, hits)
        if hits and AGENTS[self.manager_name].tier == "cloud":
            self.room.post("you", "prompt", att.inline, private=True)
            self.out.show("system", f"That request contains text from {', '.join(sorted(hits))} (private), "
                          f"so the cloud manager can't see it. Ask @ollama or @fm (on this Mac), drag "
                          f"ollama into the manager seat, or /privacy off for this session.", "error")
            return
        self.request_private = bool(hits)
        if self.write and (err := self._write_blocked()):
            self.out.show("system", err, "error")
            return
        self._set_attachment_dirs(att)
        text = self._for_agent(self.manager_name, att)
        if self.route(prompt, att) == "quick":
            return await self.quick(text)
        self.prompts += 1
        self.request_id = self.room.post("you", "prompt", text, private=self.request_private)
        latest: dict[str, str] = {}
        instruction = "Plan the user's latest request."
        for rnd in range(1, self.max_rounds + 2):
            plan = await self.ask_manager(instruction, "plan" if rnd == 1 else "review")
            tasks = {k: v for k, v in (plan.get("tasks") or {}).items() if v}
            if plan.get("done") or not tasks or rnd > self.max_rounds:
                final = plan.get("final")
                if not final:   # cap hit while it still wanted work: force a synthesis
                    plan = await self.ask_manager("The round cap is reached. Finish now with "
                                                  '{"done": true, "final": ...} using what you have.',
                                                  "review")
                    final = plan.get("final") or json.dumps(plan, indent=2)
                return self._finish(final, plan.get("apply"))
            bad = [k for k in tasks if k not in self.roster]
            for k in bad:
                self.room.post("system", "note", f"{k} is not available; its task was dropped.", rnd)
                tasks.pop(k)
            summary = "\n".join(f"→ {k}: {v if isinstance(v, str) else v.get('task', '')}"
                                for k, v in tasks.items())
            self.room.post("manager", "plan", f"{plan.get('note', '')}\n{summary}".strip(), rnd)
            self.out.show("manager", f"{plan.get('note', '')}\n{summary}".strip(), f"plan · round {rnd}")
            if not tasks:
                instruction = "None of those workers are available. Re-plan with the roster, or finish."
                continue
            self.out.status("working: " + ", ".join(tasks))
            await asyncio.gather(*(self.run_worker(k, v, self._for_agent(k, att), rnd, latest,
                                                   write=self.write and AGENTS[k].can_write)
                                   for k, v in tasks.items()))
            last = rnd >= self.max_rounds
            instruction = (f"Review round {rnd}'s results. " +
                           ("That was the last allowed round, so finish now." if last
                            else "Run another round only if it clearly adds something; otherwise finish."))

    def _finish(self, final: str, apply: str | None = None):
        self.room.post("manager", "final", final, private=self.request_private)
        shown, _ = self.extract_outputs(self.manager_name, final)
        if self.bench and self.bench.pending:
            self.suggested = apply if apply in self.bench.pending else None
            rows = [f"  {n:<8}{ch.stat}" for n, ch in self.bench.pending.items()]
            shown += ("\n\n---\n**Changes waiting** (nothing in your files has changed yet):\n```\n"
                      + "\n".join(rows) + "\n```\n"
                      + (f"Suggested: `/apply {self.suggested}`. " if self.suggested else "")
                      + "`/diff <agent>` to read one, `/apply <agent>` to apply it, `/reject` to drop them.")
        self.out.show("manager", shown, "final")

    async def quick(self, prompt: str):
        """One model answers: the agent in the manager seat, without planning or delegating."""
        name = self.manager_name
        self.prompts += 1
        self.request_id = self.room.post("you", "prompt", prompt, private=self.request_private)
        ctx = self.project_context() + "\n\nRecent conversation:\n" + render(
            self.room.since(0), config.TRANSCRIPT_CHARS, show_private=AGENTS[name].tier == "local")
        self.out.status(f"{name} answering")
        self.out.agent("manager", "working", "quick answer")
        try:
            out = await self.call("manager", "quick", AGENTS[name], prompt, ctx, progress=self._progress("manager"))
        finally:
            self.out.agent("manager", "idle")
        self.room.post("manager", "final", out, private=self.request_private)
        shown, _ = self.extract_outputs(name, out)
        self.out.show("manager", shown, "quick")

    async def direct(self, names, msg: str, att: Attached | None = None):
        """@claude …, or @claude @gpt … : a direct chat with one or more seats, no manager."""
        names = [names] if isinstance(names, str) else list(dict.fromkeys(names))
        att = att or Attached(msg, msg, msg)
        texts = {n: self._for_agent(n, att) for n in names}
        hits = set().union(*(self.is_private(t) for t in texts.values())) | \
            (att.private if self.privacy.enabled else set())
        cloud = [n for n in names if hits and AGENTS[n].tier != "local"]
        if cloud:
            self.privacy.blocked += 1
            self.out.show("system", f"blocked by privacy: that contains text from {', '.join(sorted(hits))} "
                          f"(private), so it can't go to {', '.join(cloud)} (cloud). Ask @ollama or @fm "
                          f"(on this Mac) instead, or /privacy off.", "error")
            names = [n for n in names if n not in cloud]
            if not names:
                self.room.post("you", "prompt", f"@{' @'.join(cloud)} {att.inline}", private=True)
                return
        write = self.write and any(AGENTS[n].can_write for n in names)
        if write and (err := self._write_blocked()):
            self.out.show("system", err, "error")
            return
        self._set_attachment_dirs(att)
        private = bool(hits)
        tags = " ".join(f"@{n}" for n in names)
        self.request_id = self.room.post("you", "prompt", f"{tags} {texts[names[0]]}", private=private)
        ctx = self._room_context(local=all(AGENTS[n].tier == "local" for n in names))
        prompts = {}
        for n in names:
            others = [o for o in names if o != n]
            note = CHAT_NOTE.format(name=n, others=f", together with {', '.join('@' + o for o in others)}"
                                    if others else "")
            prompts[n] = note + "\n\n" + texts[n]
        await self._each(names, "direct", prompts, ctx, "direct", write=self.write, private=private)

    def _room_context(self, local: bool = False) -> str:
        return self.project_context() + "\n\nRoom transcript so far:\n" + render(
            self.room.since(0), config.TRANSCRIPT_CHARS, show_private=local)

    async def _each(self, names, purpose: str, prompts: dict, ctx: str, kind: str | None,
                    write: bool = False, private: bool = False) -> dict:
        """Run several seats side by side. Each answer is posted to the room and, when kind is
        given, shown in full under the seat's own name. Returns {name: answer}."""
        results = {}

        async def one(n):
            t0 = time.time()
            tid = self.room.add_task(self.request_id, 0, n, purpose)
            self.out.agent(n, "working", purpose)
            try:
                out, ch = await self.work(n, purpose, prompts[n], ctx, write and AGENTS[n].can_write)
                body = out + self._change_note(ch)
                mid = self.room.post(n, {"opinion": "opinion", "vote": "vote"}.get(purpose, "result"),
                                     body, private=private)
                self.room.finish_task(tid, "done", mid)
                results[n] = body
                if ch and ch.diff:
                    cap = ch.diff if len(ch.diff) <= 15_000 else ch.diff[:15_000] + "\n…(diff cut)"
                    self.room.post(n, "diff", cap)
                if kind:
                    shown, _ = self.extract_outputs(n, body)
                    if ch and ch.files:
                        shown += f"\n\n`/diff {n}` to read it, `/apply {n}` to apply it, `/reject` to drop it."
                    self.out.show(n, shown, f"{kind} · {time.time() - t0:.0f}s" + (f" · {ch.stat}" if ch else ""))
                self.out.agent(n, "done", f"{purpose} · {time.time() - t0:.0f}s")
            except (AgentError, RuntimeError) as e:
                mid = self.room.post(n, "error", str(e))
                self.room.finish_task(tid, "error", mid)
                self.out.show(n, str(e), "error")
                self.out.agent(n, "error", str(e))
            except asyncio.CancelledError:
                self.room.finish_task(tid, "stopped")
                raise
        await asyncio.gather(*(one(n) for n in names))
        return results

    # ---- equal and council modes: no manager ----
    async def together(self, prompt: str, att: Attached, hits: set):
        """Equal mode: every seat answers on its own. Council mode: every seat gives its strategy,
        they vote on the best one, then all of them do the work following it."""
        names = [n for n in self.roster if not hits or AGENTS[n].tier == "local"]
        if hits:
            if not names:
                self.room.post("you", "prompt", att.inline, private=True)
                return self.out.show("system", f"That request quotes {', '.join(sorted(hits))} (private) and "
                                     "no local seat (ollama, fm) is on staff, so nobody can take it.", "error")
            self.out.show("system", f"Private request: only seats on this Mac take part ({', '.join(names)}).", "")
        if self.write and (err := self._write_blocked()):
            return self.out.show("system", err, "error")
        self._set_attachment_dirs(att)
        self.request_private = private = bool(hits)
        self.prompts += 1
        texts = {n: self._for_agent(n, att) for n in names}
        self.request_id = self.room.post("you", "prompt", texts[names[0]], private=private)
        ctx = self._room_context(local=all(AGENTS[n].tier == "local" for n in names))
        members = ", ".join(names)
        strategy_note = ""
        if self.mode == "council" and len(names) > 1:
            self.out.status(f"council: {len(names)} opinions")
            opinions = await self._each(names, "opinion", {n: COUNCIL_OPINION.format(names=members, request=texts[n])
                                                           for n in names}, ctx, "council · opinion",
                                        private=private)
            if not opinions:
                return self.out.show("system", "Nobody on the council answered.", "error")
            winner = await self._vote(list(opinions), opinions, texts, ctx, private)
            strategy_note = COUNCIL_WORK.format(winner=winner, strategy=opinions[winner], names=members) + "\n\n"
            names = list(opinions)
        self.out.status(f"{len(names)} seats working")
        prompts = {n: strategy_note + EQUAL_NOTE.format(names=members) + "\n\n" + texts[n] for n in names}
        await self._each(names, "equal", prompts, ctx, "equal", write=self.write, private=private)
        if self.bench and self.bench.pending:
            rows = [f"  {n:<8}{ch.stat}" for n, ch in self.bench.pending.items()]
            self.out.show("system", "**Changes waiting** (nothing in your files has changed yet):\n```\n"
                          + "\n".join(rows) + "\n```\n`/diff <agent>` to read one, `/apply <agent>` to apply "
                          "it, `/reject` to drop them.", "changes")

    async def _vote(self, names: list, opinions: dict, texts: dict, ctx: str, private: bool) -> str:
        """Each member votes for the best strategy (not its own). Returns the winner's name."""
        block = "\n\n".join(f"### {n}\n{o}" for n, o in opinions.items())
        self.out.status("council: voting")
        votes = await self._each(names, "vote", {n: COUNCIL_VOTE.format(
            me=n, choices=", ".join(o for o in names if o != n or len(names) == 1),
            request=texts[n], opinions=block) for n in names}, ctx, None, private=private)
        tally, lines = {}, []
        for voter, text in votes.items():
            m = re.search(r"VOTE\W*([A-Za-z][A-Za-z0-9]*)\W*(.*)", text, re.I)   # **VOTE:** @Claude — …
            pick = m.group(1).lower() if m else None
            if pick not in opinions or (pick == voter and len(names) > 1):
                lines.append(f"- {voter}: no valid vote" + (" (voted for itself)" if pick == voter else ""))
                continue
            tally.setdefault(pick, []).append(voter)
            reason = " ".join((m.group(2) or "").split())[:120]
            lines.append(f"- {voter} → **{pick}**" + (f": {reason}" if reason else ""))
        order = list(opinions)
        winner = max(order, key=lambda n: (len(tally.get(n, [])), -order.index(n)))
        n_votes = len(tally.get(winner, []))
        head = (f"**Council decision: {winner}'s strategy** ({n_votes} of {len(votes)} votes)"
                if n_votes else f"**No clear vote**, so the council goes with {winner}'s strategy")
        text = head + "\n\n" + "\n".join(lines) + "\n\nNow everyone works on it."
        self.room.post("system", "note", text, private=private)
        self.out.show("system", text, "council · vote")
        return winner

    # ---- write mode: compare, apply, review ----
    async def race(self, prompt: str):
        """Best of N: every agent that can write solves the same task in its own worktree;
        tests (or the manager, if there are no tests) pick the winner."""
        if err := self._write_blocked():
            return self.out.show("system", err, "error")
        names = [n for n in self.roster if AGENTS[n].can_write and AGENTS[n].tier == "cloud"]
        if len(names) < 2:
            return self.out.show("system", "A race needs at least two agents that can write.", "error")
        if self.is_private(prompt):
            return self.out.show("system", "That contains private-note text; a race uses cloud agents.", "error")
        self.prompts += 1
        self.request_private = False
        self.request_id = self.room.post("you", "prompt", f"/race {prompt}")
        self.out.show("system", f"Race: {', '.join(names)} each solve it in their own copy"
                      + (f"; `{self.test_cmd}` decides." if self.test_cmd else "; no test command, so the "
                         "manager will judge."), "/race")
        latest: dict[str, str] = {}
        await asyncio.gather(*(self.run_worker(n, prompt, prompt, 1, latest, write=True) for n in names))
        pend = self.bench.pending
        def score(n):
            ch = pend[n]
            return (ch.tests == "passed", bool(ch.files), -(ch.plus + ch.minus))
        ranked = sorted((n for n in pend if pend[n].files), key=score, reverse=True)
        table = "\n".join(f"  {n:<8}{pend[n].stat}" for n in ranked) or "  (nobody changed anything)"
        winner, why = None, ""
        passing = [n for n in ranked if pend[n].tests == "passed"]
        if self.test_cmd and passing:
            winner = passing[0]
            why = ("the only version that passes the tests" if len(passing) == 1
                   else f"passes the tests with the smallest change ({len(passing)} passed)")
        elif ranked:
            plan = await self.ask_manager(
                "This was a race: the workers each changed the project for the same request (their "
                "diffs and test results are in the room). Pick the best change. Reply "
                '{"done": true, "final": "<two or three sentences on why>", "apply": "<worker>"}', "review")
            winner = plan.get("apply") if plan.get("apply") in pend else ranked[0]
            why = plan.get("final") or "the manager's pick"
        self.suggested = winner
        text = f"**Race results**\n```\n{table}\n```\n"
        text += (f"Winner: **{winner}**: {why}\n\n`/apply {winner}` to apply it · `/diff <agent>` to compare "
                 "· `/reject` to drop them all." if winner else "No usable change.")
        self.room.post("manager", "final", text)
        self.out.show("manager", text, "final")

    def apply(self, agent: str | None) -> str:
        if not self.bench or not self.bench.pending:
            raise RuntimeError("No changes waiting.")
        agent = agent or self.suggested or (next(iter(self.bench.pending)) if len(self.bench.pending) == 1 else None)
        if not agent:
            raise RuntimeError("Which one? /apply " + " | ".join(self.bench.pending))
        msg = self.bench.apply(agent)
        self.last_applied = agent
        rest = self.bench.discard()
        if rest:
            msg += f" Dropped the others ({', '.join(rest)})."
        self.room.post("system", "note", msg)
        self.out.refresh()
        return msg

    def reject(self, agent: str | None) -> str:
        if not self.bench or not self.bench.pending:
            raise RuntimeError("No changes waiting.")
        if agent and agent not in self.bench.pending:
            raise RuntimeError(f"No change from {agent}. Waiting: {', '.join(self.bench.pending)}")
        gone = self.bench.discard(agent)
        msg = f"Dropped {', '.join(gone)}'s change{'s' * (len(gone) > 1)}."
        self.room.post("system", "note", msg)
        self.out.refresh()
        return msg

    def review_target(self, ref: str | None = None) -> tuple[str, str]:
        """-> (what, diff) for /review: uncommitted changes, a ref, or the last commit."""
        root = self.project.root
        if not self.project.is_git:
            raise RuntimeError(f"/review needs a git repository; {root} isn't one.")
        if ref:
            r = project.git(root, "diff", ref)
            if r.returncode != 0:
                raise RuntimeError(r.stderr.strip()[:300])
            return f"changes since {ref}", r.stdout
        diff = project.git(root, "diff", "HEAD").stdout
        new = project.git(root, "ls-files", "--others", "--exclude-standard").stdout.split()
        for f in new[:20]:                       # new files aren't in `git diff`
            p = root / f
            if p.is_file() and p.stat().st_size < 200_000:
                diff += project.git(root, "diff", "--no-index", "/dev/null", f).stdout
        if diff.strip():
            return "your uncommitted changes", diff
        return "the last commit", project.git(root, "show", "HEAD", "--format=%H%n%s%n%n%b").stdout

    async def review(self, agents: list[str], ref: str | None = None):
        what, diff = self.review_target(ref)
        if not diff.strip():
            return self.out.show("system", "Nothing to review.", "/review")
        if not agents:
            pick = [n for n in ("claude", "gpt", "gemini") if n in self.roster and n != self.last_applied]
            agents = pick[:1] or [self.manager_name]
        ctx = self.project_context()
        if len(diff) <= 60_000:
            task = f"{REVIEW_PROMPT}\n\nThe change ({what}):\n```diff\n{diff}\n```"
        else:
            folder = self.session_dir()
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"review-{int(time.time())}.diff"
            path.write_text(diff, encoding="utf-8")
            self._set_attachment_dirs(Attached("", "", dirs=[folder]))
            task = f"{REVIEW_PROMPT}\n\nThe change ({what}) is long; read the diff at `{path}`."
        self.request_id = self.room.post("you", "prompt", f"/review {' '.join(agents)} ({what})")
        self.out.status(f"{', '.join(agents)} reviewing {what}")

        async def one(n):
            self.out.agent(n, "working", "reviewing")
            t0 = time.time()
            try:
                out = await self.call(n, "review", AGENTS[n], task, ctx, progress=self._progress(n))
                self.room.post(n, "review", out)
                self.out.show(n, out, f"review · {what} · {time.time() - t0:.0f}s")
                self.out.agent(n, "done", f"review · {time.time() - t0:.0f}s")
            except AgentError as e:
                self.room.post(n, "error", str(e))
                self.out.show(n, str(e), "error")
                self.out.agent(n, "error", str(e))
        await asyncio.gather(*(one(n) for n in agents))

    # ---- sessions ----
    def resume(self, sid: int) -> str | None:
        row = self.room.session(sid)
        if not row:
            return f"No session #{sid}. /sessions lists them."
        if sid == self.room.session_id:
            return "That's this session."
        if self.bench and self.bench.pending:
            return "Pending changes first: /apply or /reject them."
        self.room.switch(sid)
        self.prompts = self.room.count_prompts()
        prompts = self.room.prompts(1)
        self.request_id = prompts[0]["id"] if prompts else None
        ws = Path(row["workspace"] or "")
        if row["workspace"] and ws.is_dir() and ws != self.project.root:
            self._use_project(project.load(ws))
        if row["manager"] in self.roster and AGENTS[row["manager"]].can_manage and row["manager"] != self.manager_name:
            self.set_manager(row["manager"], save=False)
        self.manager = make_manager(self.manager_name)
        if row["manager"] == self.manager_name and self.manager.persistent and row["manager_session"]:
            self.manager.session_id = row["manager_session"]   # the CLI remembers the conversation
            self.seen = self.room.last_id()
        else:
            self.seen = 0                                      # resend the room instead
        self.told_project = None
        self.room.post("system", "note", f"Resumed session #{sid}.")
        if hasattr(self.out, "replay"):
            self.out.replay(self.room.since(0))
        self.out.refresh()
        return None

    async def minutes(self) -> Path | None:
        if not self.prompts:
            return None
        self.out.status("manager writing minutes")
        self.out.agent("manager", "working", "writing minutes")
        stateless = not self.manager.persistent
        new = render(self.room.since(0 if stateless else self.seen), 40_000 if stateless else None)
        self.seen = self.room.last_id()
        head = manager_intro(self.roster) + "\n\n" if stateless or self.manager.session_id is None else ""
        try:
            text = await self.call(
                "manager", "minutes", self.manager,
                f"{head}## New in the room\n{new}\n\n## Now\nWrite the meeting minutes for this session "
                "so far as plain markdown (no JSON, no code fence) with these sections: ## Summary, "
                "## Decisions, ## Open questions, ## Next steps. Be specific and brief; the next session "
                "reads these as its only memory of this one.", raw=True, timeout=config.MANAGER_TIMEOUT_S)
        finally:
            self.out.agent("manager", "idle")
        return save_minutes(text, self.prompts)

    def shutdown(self, minutes_path=None):
        """Leave the room tidy: drop unapplied worktrees, close the session."""
        if self.bench and self.bench.pending:
            self.bench.discard()
        self.room.save_manager(self.manager_name, self.manager.session_id, str(self.project.root))
        self.room.end(self.manager.session_id, str(minutes_path) if minutes_path else None)


# ---------- headless: office -p ----------

async def run_once(prompt: str, agent: str | None = None, mode: str | None = None,
                   cwd: str | None = None, write: bool = False, echo: bool = True) -> dict:
    """One request without the dashboard. Returns {answer, agent, files, changes, session, ok}."""
    import attach
    sink = QuietSink(echo_status=echo)
    o = Office(sink)
    if cwd and (err := o.set_project(cwd)):
        return {"ok": False, "error": err}
    if mode:
        o.mode, o.route_pref = parse_mode(mode)
    if write and (err := o.set_write(True)):
        return {"ok": False, "error": err}
    att = attach.expand(prompt, attach.find(prompt, o.project.root), o.session_dir() / "attachments", o.privacy)
    t0 = time.time()
    try:
        if agent:
            if agent not in o.roster:
                return {"ok": False, "error": f"{agent} isn't available"}
            await o.direct(agent, prompt, att)
        else:
            await o.handle(prompt, att)
    except AgentError as e:
        sink.msgs.append(("system", "error", str(e)))
    answers = [m for m in sink.msgs if m[1] in ("final", "quick") or m[1].startswith(("direct", "equal"))]
    errors = [m[2] for m in sink.msgs if m[1] == "error"]
    changes = {n: {"stat": ch.stat, "files": ch.files, "tests": ch.tests, "worktree": str(ch.path),
                   "diff": str(ch.diff_file) if ch.diff_file else None}
               for n, ch in (o.bench.pending.items() if o.bench else [])}
    o.room.end(o.manager.session_id, None)     # keep worktrees: the caller decides what to apply
    return {"ok": bool(answers) and not errors, "answer": answers[-1][2] if answers else "",
            "agent": answers[-1][0] if answers else None, "errors": errors, "files": sink.files,
            "changes": changes, "session": o.room.session_id, "seconds": round(time.time() - t0, 1)}


def main():
    from commands import dispatch
    office = Office()
    missing = [n for n in AGENTS if n not in office.roster]
    print(f"{BOLD}AI Office{RESET}  workers: {', '.join(office.roster) or 'none'}"
          + (f"  {GREY}(not installed: {', '.join(missing)}){RESET}" if missing else ""))
    print(f"{GREY}/help for commands · @agent to ask one directly · /end saves minutes and quits{RESET}")
    while True:
        try:
            line = input(f"\n{BOLD}you ›{RESET} ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            line = "/end"
        if not line:
            continue
        import disco
        if disco.is_trigger(line):
            disco.plain([(n, disco.COLORS.get(n, AGENTS[n].hue)) for n in office.roster])
            continue
        try:
            if asyncio.run(dispatch(office, line)) == "quit":
                return
        except KeyboardInterrupt:
            office.busy = False
            office.room.post("system", "note", "stopped by the user")
            print(f"\n{GREY}stopped. /end to save minutes and quit.{RESET}")


def cli(argv: list[str]):
    if argv[:1] == ["mcp"]:
        import mcp_server
        return asyncio.run(mcp_server.serve())
    if argv[:1] == ["doctor"]:
        from commands import doctor_report
        text, ok = asyncio.run(doctor_report(Office(QuietSink())))
        print(text)
        return 0 if ok else 1
    ap = argparse.ArgumentParser(prog="office", description="AI Office, one request at a time.")
    ap.add_argument("-p", "--print", dest="prompt", help='the request ("-" reads stdin)')
    ap.add_argument("--json", action="store_true", help="print a JSON object instead of the answer")
    ap.add_argument("--agent", help="ask one agent directly (claude, gemini, gpt, fm)")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--quick", action="store_const", const="quick", dest="mode", help="one model, no team")
    g.add_argument("--team", action="store_const", const="team", dest="mode", help="always plan and delegate")
    ap.add_argument("--write", action="store_true", help="write mode: agents edit a git worktree")
    ap.add_argument("--cwd", help="project folder (default: the saved one)")
    ap.add_argument("--plain", action="store_true", help="the plain interactive REPL")
    a = ap.parse_args(argv)
    if a.plain or not a.prompt:
        return main()
    prompt = sys.stdin.read() if a.prompt == "-" else a.prompt
    res = asyncio.run(run_once(prompt, a.agent, a.mode, a.cwd, a.write, echo=not a.json))
    if a.json:
        print(json.dumps(res, indent=2))
    else:
        print(res.get("answer") or "\n".join(res.get("errors") or [res.get("error", "no answer")]))
        for n, ch in (res.get("changes") or {}).items():
            print(f"\n{n}: {ch['stat']}  worktree {ch['worktree']}", file=sys.stderr)
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(cli(sys.argv[1:]) or 0)
