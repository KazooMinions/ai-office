"""Commands layer. Both front ends (tui.py and the plain REPL in office.py) send every line
the user types to dispatch(); nothing else parses input.

A line is one of:
  /name args…      a command from REGISTRY (or a bare alias like `quit`)
  @agent message   ask one agent directly
  anything else    a request for the manager

Commands that call no model run even while a request is in progress (/usage, /tasks…).
"""
import asyncio
import copy
import difflib
import importlib.metadata
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Awaitable, Callable

import attach
import config
import project
import state as st
import vault
import voice
from adapters import AGENTS, KINDS, LIMITS, AgentError, strengths


@dataclass
class Cmd:
    name: str
    usage: str
    summary: str
    handler: Callable[..., Awaitable[str | None]]
    aliases: tuple = ()
    models: bool = False       # calls a model: needs the office idle, Esc can stop it
    idle_only: bool = False    # must wait for the current request even without model calls


REGISTRY: dict[str, Cmd] = {}
ALIASES: dict[str, str] = {}
BARE = {"quit": "quit", "exit": "quit", "help": "help", "?": "help"}   # whole-line words


def command(name, usage="", summary="", aliases=(), models=False, idle_only=False):
    def wrap(fn):
        REGISTRY[name] = Cmd(name, usage or f"/{name}", summary, fn, aliases, models, idle_only)
        for a in aliases:
            ALIASES[a] = name
        return fn
    return wrap


def lookup(name: str) -> Cmd | None:
    return REGISTRY.get(name) or REGISTRY.get(ALIASES.get(name, ""))


def parse(line: str) -> tuple[str, str, list[str]]:
    """-> (kind, name, args) with kind in cmd | mention | prompt."""
    line = line.strip()
    if line.startswith("/"):
        try:
            parts = shlex.split(line[1:])
        except ValueError:                    # unbalanced quote: fall back to plain split
            parts = line[1:].split()
        return ("cmd", parts[0].lower(), parts[1:]) if parts else ("cmd", "help", [])
    if line.lower() in BARE:
        return "cmd", BARE[line.lower()], []
    # @claude …, @claude @gpt …, or a seat named mid-sentence ("what do you think, @gpt?")
    lead = re.match(r"((?:@[A-Za-z][A-Za-z0-9]*\s*)+)(.*)", line, re.S)
    if lead:
        names = [n.lower() for n in re.findall(r"@([A-Za-z][A-Za-z0-9]*)", lead.group(1))]
        if not all(n in AGENTS for n in names) and re.fullmatch(r"@[A-Za-z]+(\s.*)?", line, re.S):
            return "mention", names[0], [lead.group(2).strip()]      # unknown name: dispatch says so
        if all(n in AGENTS for n in names):
            return "mention", ",".join(dict.fromkeys(names)), [lead.group(2).strip()]
    inline = [n.lower() for n in re.findall(r"(?<![\w@/.])@([A-Za-z][A-Za-z0-9]*)\b(?![/.]\w)", line)
              if n.lower() in AGENTS]
    if inline:
        return "mention", ",".join(dict.fromkeys(inline)), [line]
    return "prompt", "", [line]


def is_long(line: str) -> bool:
    """True if this line will call a model (front ends run these where Esc can stop them)."""
    kind, name, _ = parse(line)
    if kind != "cmd":
        return True
    cmd = lookup(name)
    return bool(cmd and cmd.models)


async def dispatch(office, line: str) -> str | None:
    """Run one line. Returns "quit" when the front end should close."""
    kind, name, args = parse(line)
    say = lambda text, tag="": office.out.show("system", text, tag)

    if kind == "cmd":
        cmd = lookup(name)
        if cmd is None:
            near = difflib.get_close_matches(name, list(REGISTRY) + list(ALIASES), n=1, cutoff=0.5)
            say(f"Unknown command /{name}." + (f" Did you mean /{near[0]}?" if near else "")
                + " /help lists them.", "error")
            return None
        if (cmd.models or cmd.idle_only) and office.busy:
            say(f"/{cmd.name} has to wait: the office is busy. Esc stops the current run.", "error")
            return None
        if cmd.models:
            return await _busy(office, cmd.handler(office, args))
        try:
            return await cmd.handler(office, args)
        except AgentError as e:
            say(str(e), "error")
            return None

    if office.busy:
        say("Still working on the last request. Esc stops it; commands like /usage still work.", "error")
        return None
    if kind == "mention":
        names = name.split(",")
        for n in names:
            if n not in AGENTS:
                say(f"No agent called @{n}. Agents: " + ", ".join(f"@{a}" for a in AGENTS), "error")
                return None
            if n not in office.roster:
                say(f"@{n} isn't installed. /agents shows who's available.", "error")
                return None
        if not args[0]:
            say(f"Usage: @{names[0]} <message>   (or @claude @gpt <message> to ask several)", "error")
            return None
        return await _busy(office, office.direct(names, args[0], _attach(office, args[0])))
    return await _busy(office, office.handle(args[0], _attach(office, args[0])))


def _attach(office, text: str):
    """Files named in the prompt (@path, or a path dragged into the terminal)."""
    paths = attach.find(text, office.project.root)
    notes = vault.for_request(text, office.privacy)          # [[Note]], or "…my notes about X…"
    paths += [n.path for n in notes if n.path not in paths]
    if notes:
        if hook := getattr(office.out, "vault_used", None):
            hook([n.name for n in notes])
        if not vault.linked(text, office.privacy):
            office.out.show("system", "from your vault: " + ", ".join(n.name for n in notes), "")
    att = attach.expand(text, paths, office.session_dir() / "attachments", office.privacy)
    if note := getattr(office, "reply_note", ""):       # spoken request: how long the answer should be
        office.reply_note = ""
        att.prompt, att.inline = f"{att.prompt}\n\n{note}", f"{att.inline}\n\n{note}"
        att.full = f"{att.full}\n\n{note}" if att.full else att.full
    if att.files:
        office.out.show("system", "attached: " + ", ".join(a.label for a in att.files)
                        + ("  (private: only fm may see it)" if att.private else ""), "")
    return att


async def _busy(office, coro):
    office.busy = True
    try:
        return await coro
    except AgentError as e:
        office.room.post("system", "error", str(e))
        office.out.show("system", str(e), "error")
    finally:
        office.busy = False


# ---------------- formatting helpers ----------------

def _k(n) -> str:
    if n is None:
        return "–"
    return f"{n / 1000:.1f}k" if n >= 1000 else str(int(n))


def _secs(s) -> str:
    s = int(s or 0)
    return f"{s // 60}m{s % 60:02d}s" if s >= 60 else f"{s}s"


def _cut(text: str, n: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1] + "…"


# ---------------- commands ----------------

@command("help", "/help [command]", "What this app does, how to use it, and every command",
         aliases=("h", "commands"))
async def _help(office, args):
    if args:
        cmd = lookup(args[0].lstrip("/"))
        if not cmd:
            return office.out.show("system", f"No command /{args[0]}.", "error")
        extra = f"\naliases: {', '.join('/' + a for a in cmd.aliases)}" if cmd.aliases else ""
        cost = "\ncalls a model" if cmd.models else "\nno model calls; works while the office is busy" \
            if not cmd.idle_only else "\nno model calls; waits for the current request"
        return office.out.show("system", f"{cmd.usage}\n{cmd.summary}{extra}{cost}", "/help")
    width = max(len(c.usage) for c in REGISTRY.values())
    guide = f"""AI OFFICE: one room, several AIs, and you.
Three modes (now: {office.mode}; /mode or click the mode in the header to switch):
  manager  you talk to the manager (now: {office.manager_name}). Short questions get a quick answer;
           real work gets planned, handed to the staff, reviewed and summed up. Only the
           manager writes to you: staff results are folded (click ▶) and code goes to Outputs.
  equal    no boss: every seat answers on its own, and you read every answer.
  council  every seat posts its strategy, they vote on the best one, then all of them do the
           work following it (equal mode).

HOW TO
  Ask anything            Type it and press Enter.
  Chat with one AI        @claude, @gemini, @gpt, @ollama or @fm, then your message, in any mode.
                          @claude @gpt … asks several at once; "what do you think, @gpt?" works too.
  Attach a file           Drag it into the prompt, or type @path/to/file (PDF, Word, text, images).
  Change the manager      Drag a staff name (the ⠿ handle) onto the MANAGER SEAT box,
                          or type /manager gemini. The AI OFFICE title takes its color:
                          claude orange · gemini blue · gpt white · ollama lavender.
                          fm can't manage. A local manager (ollama) may see private notes.
  Pick a model            Use the dropdown left of each name. Choices are saved.
  Add an AI               Click ＋ add staff under the cards: another Ollama model, any
                          OpenAI-compatible API (key kept in your Keychain), or any AI CLI. /staff
  Work on code            /cd ~/your/project, then /write on: agents edit their own copy (a git
                          worktree), tests run on every change, and you /diff, /apply or /reject.
                          /race <task> has every agent try; /review checks your changes.
  Earlier conversations   /sessions lists them, /resume N picks one up again.
  Copy an answer          /copy (or Ctrl+Y). Text you select in the prompt box is copied right
                          away, so Cmd+C just works. Elsewhere on screen, Option-drag selects.
  Send a picture          Ctrl+V pastes a screenshot or copied image as [image 1]; it goes with
                          your message. Dragging a file in works too. Claude, GPT, Gemini and
                          vision models in Ollama (gemma4) can see it.
  Keep notes private      Private notes only go to local seats: fm ("system") and ollama (not
                          its -cloud models). Cloud calls that quote them are blocked. /privacy.
  Talk to it              Ctrl+T (or click ◉ left of the prompt) and speak; it sends when you
                          stop and reads the answer aloud. /voice wake on: say "Jarvis, …".
                          Talk over it to cut in; reply right after it speaks. Spoken answers
                          are short unless you say "explain". Speech stays on this Mac. /voice
  Use your vault          [[Note]] attaches a note from your Obsidian vault (type [[ to pick).
                          Asking about "my notes" brings the best matches. /vault search, open, orb.
  Something broken?       /doctor checks every CLI, login and setting, and says how to fix it.
  Keys                    ↑↓ earlier prompts · Ctrl+G write a long prompt in your editor ·
                          Esc stop · Ctrl+T talk · Ctrl+Y copy answer · Ctrl+E save minutes &
                          quit · Ctrl+Q quit · Ctrl+B side panel · Ctrl+L clear feed

COMMANDS  (type / to pick one; ↑↓ to move, Tab to complete, Enter to run)"""
    lines = [guide] + [f"  {c.usage.ljust(width)}  {c.summary}{'  (model)' if c.models else ''}"
                       for c in REGISTRY.values()]
    lines += ["", "(model) = uses a model call. Everything else is free and works mid-run."]
    office.out.show("system", "\n".join(lines), "/help")


@command("usage", "/usage [session|today|all]", "Calls, time and tokens per agent", aliases=("u", "cost"))
async def _usage(office, args):
    scope = (args[0] if args else "session").lower()
    if scope not in ("session", "today", "all"):
        return office.out.show("system", "Usage: /usage [session|today|all]", "error")
    midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    rows = office.room.usage(since_ts=midnight if scope == "today" else None,
                             this_session=scope == "session")
    head = f"{'agent':<9}{'calls':>6}{'ok':>5}{'time':>9}{'tokens in':>11}{'out':>8}{'API-equiv':>11}"
    lines = [f"usage · {scope}", head, "─" * len(head)]
    tot = dict(calls=0, ok=0, seconds=0.0, tin=0, tout=0, cost=0.0)
    for r in rows:
        lines.append(f"{r['agent']:<9}{r['calls']:>6}{r['ok']:>5}{_secs(r['seconds']):>9}"
                     f"{_k(r['tin']):>11}{_k(r['tout']):>8}"
                     f"{('$%.3f' % r['cost']) if r['cost'] else '–':>11}")
        for k in tot:
            tot[k] += r[k] or 0
    if not rows:
        lines.append("(no calls yet)")
    else:
        lines += ["─" * len(head),
                  f"{'total':<9}{tot['calls']:>6}{tot['ok']:>5}{_secs(tot['seconds']):>9}"
                  f"{_k(tot['tin']):>11}{_k(tot['tout']):>8}"
                  f"{('$%.3f' % tot['cost']) if tot['cost'] else '–':>11}"]
    lines += ["", "subscription limits:"] + await _limit_lines()
    hits = office.room.last_limit_errors()
    if hits:
        lines.append("")
        lines += [f"limit · {h['agent']} at {datetime.fromtimestamp(h['ts']):%d %b %H:%M}: "
                  f"{_cut(h['error'], 110)}" for h in hits]
    lines += ["", "Counts are what this office measured. API-equiv is Claude's own estimate of what the",
              "calls would cost on the API; on a subscription you pay nothing per call."]
    office.out.show("system", "\n".join(lines), "/usage")


@command("agents", "/agents", "Who's on staff: installed, version, calls, last error",
         aliases=("staff", "roster"))
async def _agents(office, args):
    names = ["manager"] + list(AGENTS)
    agents = [AGENTS[office.manager_name] if n == "manager" else AGENTS[n] for n in names]
    versions = await asyncio.gather(*(a.version() if a.available else _none() for a in agents))
    calls = {r["agent"]: r for r in office.room.usage(this_session=True)}
    errs = {r["agent"]: r["error"] for r in office.room.db.execute(
        "SELECT agent, error FROM calls WHERE ok=0 AND session_id=? ORDER BY id",
        (office.room.session_id,))}
    lines = []
    for n, a, v in zip(names, agents, versions):
        state = "online" if a.available else "not installed"
        c = calls.get(n)
        who = f"{n} ({office.manager_name})" if n == "manager" else n
        lines.append(f"{_cut(who, 18):<19}{a.tier:<6}{(a.model or 'default'):<22}{state:<15}{_cut(v or '', 22):<24}"
                     f"{(str(c['calls']) + ' calls') if c else '0 calls'}")
        if n in errs:
            lines.append(f"{'':<19}last error: {_cut(errs[n], 90)}")
    office.out.show("system", "\n".join(lines), "/agents")


async def _none():
    return ""


@command("ping", "/ping [agent…]", "Tiny test call: checks login and limits", models=True)
async def _ping(office, args):
    names = [a.lstrip("@") for a in args] or list(office.roster)
    bad = [n for n in names if n not in office.roster]
    if bad:
        return office.out.show("system", f"Not available: {', '.join(bad)}", "error")

    async def one(n):
        t0 = time.time()
        office.out.agent(n, "working", "ping")
        try:
            r = await office.call(n, "ping", AGENTS[n], "Reply with exactly: pong", timeout=120)
            office.out.agent(n, "done", f"ping · {time.time() - t0:.0f}s")
            return f"{n:<8} ✓ {time.time() - t0:>4.0f}s  {_cut(r, 30)}"
        except AgentError as e:
            office.out.agent(n, "error", str(e))
            return f"{n:<8} ✗ {time.time() - t0:>4.0f}s  {_cut(e, 100)}"
    office.out.status("pinging " + ", ".join(names))
    lines = await asyncio.gather(*(one(n) for n in names))
    office.out.show("system", "\n".join(lines), "/ping")


@command("tasks", "/tasks [all]", "Tasks from the latest request (or the whole session)", aliases=("t",))
async def _tasks(office, args):
    rows = office.room.tasks(None if args[:1] == ["all"] else office.request_id) \
        if (args[:1] == ["all"] or office.request_id) else []
    if not rows:
        return office.out.show("system", "No tasks yet.", "/tasks")
    icon = {"working": "…", "done": "✓", "error": "✗", "stopped": "■"}
    now = time.time()
    lines = [f"{icon.get(r['status'], '?')} #{r['id']:<4}{('r' + str(r['round'])) if r['round'] else 'direct':<7}"
             f"{r['agent']:<8}{r['status']:<9}{_secs((r['finished'] or now) - r['started']):>7}  "
             f"{_cut(r['task'], 70)}" for r in rows]
    office.out.show("system", "\n".join(lines), "/tasks")


def build_brief(office) -> str:
    """The briefing an agent walking in would read. Built from the room: no model call."""
    now = datetime.now()
    prompts = office.room.prompts(5)
    final = office.room.last("manager", "final")
    tasks = office.room.tasks(office.request_id) if office.request_id else []
    goal = prompts[0]["content"] if prompts else "(no request yet this session)"
    out = [
        "---", "type: briefing", "tags: [ai-office]",
        f"summary: Current state of AI Office. Read this before starting work.",
        f"updated: {now:%Y-%m-%d %H:%M}", f"session: {office.room.session_id}", "---", "",
        "# AI Office briefing", "",
        "## Current request", goal, "",
        "## Tasks on it",
        *([f"- [{'x' if t['status'] == 'done' else ' '}] **{t['agent']}** ({t['status']}): "
           f"{_cut(t['task'], 160)}" for t in tasks] or ["- none"]),
        "", "## Latest answer from the manager",
        _cut(final["content"], 1500) if final else "(none yet)", "",
        "## Recent requests this session",
        *([f"- {_cut(p['content'], 120)}" for p in prompts] or ["- none"]),
        "", "## Staff", *[f"- {n}: {strengths(n)}" for n in office.roster],
    ]
    return "\n".join(out) + "\n"


@command("brief", "/brief [save]", "Show the briefing an incoming agent would read; save writes it to the vault",
         aliases=("briefing",))
async def _brief(office, args):
    text = build_brief(office)
    if args[:1] == ["save"]:
        config.VAULT_DIR.mkdir(parents=True, exist_ok=True)
        path = config.VAULT_DIR / "Briefing.md"
        path.write_text(text, encoding="utf-8")
        return office.out.show("system", f"Briefing saved to {path}", "/brief")
    office.out.show("system", text, "/brief")


@command("minutes", "/minutes", "Write meeting minutes to the vault now, without quitting", models=True)
async def _minutes(office, args):
    path = await office.minutes()
    office.out.show("system", f"Minutes saved to {path}" if path else "Nothing to minute yet.", "/minutes")


@command("rounds", "/rounds [N]", "Show or set the worker-round cap for this session", idle_only=True)
async def _rounds(office, args):
    if not args:
        return office.out.show("system", f"Round cap: {office.max_rounds}", "/rounds")
    if not args[0].isdigit() or not 1 <= int(args[0]) <= 10:
        return office.out.show("system", "Usage: /rounds N   (1–10)", "error")
    office.max_rounds = int(args[0])
    office.out.show("system", f"Round cap set to {office.max_rounds} for this session.", "/rounds")


@command("manager", "/manager [agent]", "Show or change who sits in the manager seat", idle_only=True,
         aliases=("boss",))
async def _manager(office, args):
    if not args:
        m = AGENTS[office.manager_name]
        return office.out.show("system", f"Manager: {office.manager_name} · {m.model or 'default model'}"
                               f" · {'keeps its session' if office.manager.persistent else 'stateless (room resent each turn)'}",
                               "/manager")
    err = office.set_manager(args[0].lstrip("@").lower())
    office.out.show("system", err or f"{office.manager_name} is now the manager.",
                    "error" if err else "/manager")


@command("model", "/model [agent] [model|default]", "Show or set the model an agent uses")
async def _model(office, args):
    if not args:
        lines = [f"{n:<8}{(a.model or 'default'):<24}{'' if a.available else 'not installed'}"
                 for n, a in AGENTS.items()]
        return office.out.show("system", "\n".join(lines), "/model")
    name = args[0].lstrip("@").lower()
    if name not in AGENTS:
        return office.out.show("system", f"No agent called {name}.", "error")
    opts = await office.model_options(name)
    if len(args) == 1:
        bad = set(office.state["unavailable"].get(name, []))
        listed = [f"{o}{'  (unavailable)' if o in bad else ''}" for o in opts] or ["(CLI default only)"]
        return office.out.show("system", f"{name}: {AGENTS[name].model or 'default'}\noptions: "
                               + ", ".join(listed), "/model")
    choice = None if args[1] == "default" else args[1]
    if choice and choice in office.state["unavailable"].get(name, []):
        return office.out.show("system", f"{choice} didn't work for {name} last time. "
                               "/models check retests.", "error")
    office.set_model(name, choice)
    office.out.show("system", f"{name} now uses {choice or 'its default model'}.", "/model")


@command("models", "/models [check]", "List model options; check pings each one to grey out what fails",
         models=True)
async def _models(office, args):
    names = [n for n in AGENTS if n in office.roster]
    opts = await asyncio.gather(*(office.model_options(n) for n in names))
    if args[:1] != ["check"]:
        lines = []
        for n, o in zip(names, opts):
            bad = set(office.state["unavailable"].get(n, []))
            lines.append(f"{n:<8}" + ", ".join(f"{x}{'✗' if x in bad else ''}" for x in o))
        return office.out.show("system", "\n".join(lines) + "\n\n✗ = failed last check. "
                               "/models check pings every option (one small call each).", "/models")
    office.out.status("checking models")
    results = []

    async def probe(n, model):
        agent = copy.copy(AGENTS[n])
        agent.model = model
        try:
            await office.call(n, "ping", agent, "Reply with exactly: pong", timeout=120)
            return n, model, None
        except AgentError as e:
            return n, model, str(e)
    for n, o in zip(names, opts):
        if n == "fm":
            continue
        results += await asyncio.gather(*(probe(n, m) for m in o))
    for n in names:
        office.state["unavailable"][n] = [m for (a, m, err) in results if a == n and err]
    st.save(office.state)
    office.out.refresh()
    lines = [f"{'✓' if not err else '✗'} {n:<8}{m:<26}{_cut(err or '', 70)}" for n, m, err in results]
    office.out.show("system", "\n".join(lines), "/models check")


@command("privacy", "/privacy [on|off|refresh]", "Privacy tiers: what's private and who may see it")
async def _privacy(office, args):
    p = office.privacy
    if args[:1] == ["off"]:
        p.enabled = False
        office.room.post("system", "note", "privacy guard turned off for this session")
    elif args[:1] == ["on"]:
        p.enabled = True
    elif args[:1] == ["refresh"]:
        p.refresh()
        AGENTS["claude"].deny = p.deny_rules()
    files = p.files()
    lines = [f"guard: {'ON' if p.enabled else 'OFF (this session only)'} · blocked so far: {p.blocked}", "",
             "tiers:"] + [f"  {n:<8}{a.tier:<7}{'may see private notes' if a.tier == 'local' else 'blocked from private notes'}"
                          for n, a in AGENTS.items()]
    lines += ["", f"private notes ({len(files)}):"] + ([f"  {f.name}" for f in files] or ["  none"])
    lines += ["", "Private = listed in PRIVATE_PATHS, or a note under PRIVATE_SCAN_DIRS with",
              "`private: true` or a #private tag. Cloud calls containing their text are blocked;",
              "Claude workers also can't open them. /privacy refresh rescans after you tag notes."]
    office.out.show("system", "\n".join(lines), "/privacy")


@command("outputs", "/outputs", "Files the agents produced this session", aliases=("files",))
async def _outputs(office, args):
    rows = office.room.outputs()
    if not rows:
        return office.out.show("system", "No files yet. Long code blocks are saved here automatically.",
                               "/outputs")
    lines = [f"{r['agent']:<8}{r['lines']:>5} lines  {r['path']}" for r in rows]
    office.out.show("system", "\n".join(lines), "/outputs")


@command("clear", "/clear", "Clear the feed (the room keeps everything)", aliases=("cls",))
async def _clear(office, args):
    if hasattr(office.out, "clear"):
        office.out.clear()


@command("end", "/end", "Write minutes to the vault, then quit", models=True)
async def _end(office, args):
    path = None
    if office.prompts:
        try:
            path = await office.minutes()
        except AgentError as e:
            office.out.show("system", f"Couldn't write minutes: {e}\n/quit closes without them.", "error")
            return None
    office.shutdown(path)
    office.out.show("system", f"Minutes saved to {path}" if path else "Nothing to minute. Bye.", "/end")
    return "quit"


@command("quit", "/quit", "Quit without minutes", aliases=("exit", "q"))
async def _quit(office, args):
    office.shutdown()
    return "quit"


# ---------------- limits (for /usage) ----------------

LIMIT_NAMES = {"five_hour": "5-hour", "seven_day": "7-day", "seven_day_opus": "7-day Opus",
               "seven_day_sonnet": "7-day Sonnet"}


async def _limit_lines() -> list[str]:
    out = []
    c = LIMITS.get("claude")
    if c:
        parts = []
        for k, v in sorted(c.items()):
            used = v.get("used")
            amount = f"{used:.0%} used" if isinstance(used, (int, float)) else (v.get("status") or "?")
            reset = f", resets {datetime.fromtimestamp(v['resets']):%a %H:%M}" if v.get("resets") else ""
            parts.append(f"{LIMIT_NAMES.get(k, k.replace('_', ' '))} {amount}{reset}")
        out.append("  claude   " + " · ".join(parts))
    else:
        out.append("  claude   reported after its first call in this run")
    g = AGENTS.get("gemini")
    if g and g.available:
        q = await g.quota()
        out.append("  gemini   " + (q or "couldn't read `agy usage`"))
    out.append("  gpt      codex doesn't report it")
    out.append("  fm       on-device: no limit")
    return out


# ---------------- modes, copy, sessions ----------------

@command("mode", "/mode [manager|equal|council]", "Who answers: the manager, every seat, or a council that votes")
async def _mode(office, args):
    if not args:
        return office.out.show("system", f"Mode: {office.mode}\n"
                               "  manager  only the manager answers you (it may delegate behind the scenes)\n"
                               "  equal    every seat answers on its own; you see all the answers\n"
                               "  council  every seat gives its strategy, they vote, then all of them work on it\n"
                               "@name always chats with one seat directly, in any mode.", "/mode")
    m = args[0].lower()
    if m not in ("manager", "equal", "council", "auto", "quick", "team"):
        return office.out.show("system", "Usage: /mode manager|equal|council", "error")
    office.set_mode(m)
    office.out.show("system", f"Mode set to {office.mode} (saved).", "/mode")


VOICE_DEFAULT = {"wake": False, "replies": "voice", "voice": voice.VOICE, "locale": "en-US", "orb": True,
                 "pause": voice.PAUSE, "followup": True}
NEEDS_MODEL = ("Voice needs Apple's on-device English speech model, which isn't on this Mac yet. "
               "Type /voice setup to download it (once; macOS keeps it, like dictation).")


def voice_settings(office) -> dict:
    return {**VOICE_DEFAULT, **office.state.get("voice", {})}


def _voice_save(office, **changes):
    office.state["voice"] = {**voice_settings(office), **changes}
    st.save(office.state)
    if hook := getattr(office.out, "voice_changed", None):     # the dashboard applies it now
        hook()


@command("vault", "/vault [search WORDS|open NOTE|orb]", "Your Obsidian vault: [[Note]] attaches one; search, open, see it as an orb")
async def _vault(office, args):
    say = lambda text, tag="/vault": office.out.show("system", text, tag)
    sub = args[0].lower() if args else ""
    rest = " ".join(args[1:]).strip()
    if not sub:
        s = vault.stats(office.privacy)
        if not s["root"]:
            return say(f"No vault found at {config.VAULT_DIR.parent}. Set VAULT_DIR in config_local.py.", "error")
        hubs = ", ".join(f"{n} ({d})" for n, d in s["hubs"]) or "none yet"
        return say(f"VAULT  {s['root'].name} · {s['notes']} notes · {s['links']} links · {s['private']} private\n"
                   f"  most linked   {hubs}\n"
                   "  [[Note]] in a message attaches it (type [[ to pick one). Asking about \"my notes\" or\n"
                   "  \"my vault\" attaches the best matches. Private notes go to local seats only.\n"
                   "  /vault search WORDS · /vault open NOTE · /vault orb")
    if sub in ("search", "find", "s"):
        if not rest:
            return say("Usage: /vault search WORDS", "error")
        found = vault.search(rest, office.privacy, limit=8)
        if not found:
            return say(f"Nothing in the vault matches “{rest}”.")
        return say("\n".join(f"[[{n.name}]]{'  🔒' if n.private else ''}\n   {vault.snippet(n, rest)}"
                             for n, _ in found))
    if sub == "open":
        n = vault.find(rest, office.privacy) if rest else None
        if not n:
            return say("Usage: /vault open NOTE   (no such note)" if rest else "Usage: /vault open NOTE", "error")
        vault.open_in_obsidian(n)
        return say(f"Opening {n.name} in Obsidian.")
    if sub == "orb":
        if hook := getattr(office.out, "orb", None):
            return hook()
        return say("The orb lives in the dashboard (office).", "error")
    say("Usage: /vault [search WORDS|open NOTE|orb]", "error")


@command("voice", "/voice [setup|pause S|followup on|off|wake on|off|replies …|voice NAME|orb on|off|test]",
         "Talk to the office (Ctrl+T) and hear it answer; talk over it to cut in; \"Jarvis, …\" wake word")
async def _voice(office, args):
    cfg = voice_settings(office)
    sub = args[0].lower() if args else ""
    say = lambda text, tag="/voice": office.out.show("system", text, tag)
    if not sub:
        info = await asyncio.to_thread(voice.check, cfg["locale"])
        if "error" in info:
            model, mic = info["error"], "?"
        else:
            model = {"installed": f"installed ({info.get('locale', cfg['locale'])}), runs on this Mac",
                     "not-installed": "not downloaded yet: /voice setup",
                     "downloading": "downloading…"}.get(info.get("model"), "not supported here")
            mic = {"allowed": "allowed", "ask": "macOS asks the first time you talk",
                   "denied": "blocked: System Settings › Privacy & Security › Microphone › your terminal"
                   }.get(info.get("mic"), info.get("mic", "?"))
        replies = {"voice": "read aloud when you spoke the request", "always": "always read aloud",
                   "off": "never read aloud"}[cfg["replies"]]
        return say("VOICE   Ctrl+T (or click the ◉ mic) and talk; it sends when you stop.\n"
                   "        Ctrl+T again sends early · Esc cancels, or hushes a reply being read.\n"
                   f"  speech model  {model}\n"
                   f"  microphone    {mic}\n"
                   f"  wake word     {'on: say \"Jarvis, …\" any time' if cfg['wake'] else 'off  (/voice wake on)'}\n"
                   f"  replies       {replies}  (/voice replies on|always|off)\n"
                   f"  voice         {cfg['voice']}  (/voice voice NAME · /voice voices · /voice test)\n"
                   f"  pause         {cfg['pause']:g} s of quiet sends it  (/voice pause SECONDS)\n"
                   f"  talk-over     {'on: talk over it to cut in, reply right after it speaks' if cfg['followup'] else 'off'}"
                   "  (/voice followup on|off)\n"
                   "  answers       short when you speak; say \"explain…\" or \"in detail\" for a long one\n"
                   f"  orb           {'on' if cfg['orb'] else 'off'}  (/voice orb on|off · /vault orb to look at it)\n"
                   "Your voice is turned into text on this Mac; only the text goes to the AIs, as if typed.")
    if sub == "setup":
        info = await asyncio.to_thread(voice.check, cfg["locale"])
        if "error" in info:
            return say(info["error"], "error")
        if info.get("model") == "installed":
            return say("The speech model is already installed. Press Ctrl+T and talk.")
        office.out.status("downloading Apple's speech model")
        res = await asyncio.to_thread(voice.install_model, cfg["locale"])
        if res.get("model") != "installed":
            return say(res.get("error") or res.get("message") or "The download didn't finish.", "error")
        return say("Speech model installed. Press Ctrl+T (or click ◉) and talk.")
    if sub == "wake":
        on = (args[1].lower() if len(args) > 1 else "on") in ("on", "yes", "true", "1")
        _voice_save(office, wake=on)
        return say("Wake word on: say \"Jarvis\" and then your request, any time the dashboard is open. "
                   "The mic stays open while it's on (on this Mac only)." if on else "Wake word off.")
    if sub == "replies":
        m = {"on": "voice", "voice": "voice", "always": "always", "off": "off"}.get(
            args[1].lower() if len(args) > 1 else "", None)
        if not m:
            return say("Usage: /voice replies on|always|off", "error")
        _voice_save(office, replies=m)
        return say({"voice": "Replies to spoken requests are read aloud.", "always": "Every reply is read aloud.",
                    "off": "Replies stay silent."}[m])
    if sub == "voices":
        names = await asyncio.to_thread(voice.voices)
        return say("Voices on this Mac: " + ", ".join(names) + "\nDaniel (British) is the default butler. "
                   "More in System Settings › Accessibility › Spoken Content.")
    if sub == "voice":
        name = " ".join(args[1:]).strip()
        if not name:
            return say("Usage: /voice voice NAME   (/voice voices lists them)", "error")
        if not await asyncio.to_thread(voice.has_voice, name):
            return say(f"No voice called {name}. /voice voices lists them.", "error")
        _voice_save(office, voice=name)
        return say(f"Voice set to {name}. /voice test to hear it.")
    if sub == "test":
        if hook := getattr(office.out, "speak", None):
            hook("Good evening. The office is listening. What shall we work on?")
            return say(f"Speaking as {cfg['voice']}…")
        return say("Voice works in the dashboard.", "error")
    if sub == "pause":
        try:
            secs = float(args[1])
        except (IndexError, ValueError):
            return say(f"Usage: /voice pause SECONDS   (now {cfg['pause']:g}; how long a pause sends what you said)",
                       "error")
        secs = max(0.8, min(6.0, secs))
        _voice_save(office, pause=secs)
        return say(f"It now waits {secs:g} s of quiet before sending.")
    if sub in ("followup", "follow-up", "talkover", "barge"):
        on = (args[1].lower() if len(args) > 1 else "on") in ("on", "yes", "true", "1")
        _voice_save(office, followup=on)
        return say("Talk-over on: talk while it answers to cut in, and reply right after it speaks, no Ctrl+T."
                   if on else "Talk-over off: press Ctrl+T (or Esc) to cut in.")
    if sub == "orb":
        on = (args[1].lower() if len(args) > 1 else "on") in ("on", "yes", "true", "1")
        _voice_save(office, orb=on)
        return say("The orb shows while you talk to the office." if on else "No orb: voice works in the background.")
    if sub in ("stop", "hush"):
        if hook := getattr(office.out, "hush", None):
            hook()
        return
    say("Usage: /voice [setup|wake on|off|replies on|always|off|voice NAME|voices|test]", "error")


def copy_text(text: str):
    subprocess.run(config.CLIPBOARD_CMD, input=text, text=True, check=True)


@command("copy", "/copy [N|code|all]", "Copy the last answer (or the Nth, the newest file, or the whole session)",
         aliases=("cp", "y"))
async def _copy(office, args):
    from room import render
    arg = (args[0] if args else "1").lower()
    if arg == "all":
        text, what = render(office.room.since(0), show_private=True), "the whole session"
    elif arg == "code":
        rows = office.room.outputs(1)
        if not rows:
            return office.out.show("system", "No files yet.", "error")
        text, what = open(rows[0]["path"], encoding="utf-8").read(), rows[0]["path"].rsplit("/", 1)[-1]
    elif arg.isdigit() and int(arg) >= 1:
        rows = office.room.answers(int(arg))
        if len(rows) < int(arg):
            return office.out.show("system", "No answer that far back." if rows else "No answers yet.", "error")
        r = rows[int(arg) - 1]
        text, what = r["content"], f"{r['speaker']}'s answer"
    else:
        return office.out.show("system", "Usage: /copy [N|code|all]", "error")
    try:
        copy_text(text)
    except (OSError, subprocess.CalledProcessError) as e:
        return office.out.show("system", f"Couldn't copy: {e}", "error")
    office.out.show("system", f"Copied {what} ({len(text):,} characters).", "/copy")


def _title(text: str) -> str:
    return _cut(text.split("\n\n## Attached files")[0], 64)


@command("sessions", "/sessions", "Earlier conversations; /resume N picks one up", aliases=("ls",))
async def _sessions(office, args):
    rows = office.room.sessions(15)
    if not rows:
        return office.out.show("system", "No earlier sessions yet.", "/sessions")
    lines = []
    for r in rows:
        here = "●" if r["id"] == office.room.session_id else " "
        lines.append(f"{here} #{r['id']:<4}{datetime.fromtimestamp(r['last_ts']):%d %b %H:%M}  "
                     f"{r['prompts']:>2} req  {(r['manager'] or ''):<7}{_title(r['title'] or '')}")
    office.out.show("system", "\n".join(lines) + "\n\n/resume N continues one, with its manager's memory.",
                    "/sessions")


@command("resume", "/resume N", "Continue an earlier session where it left off", idle_only=True)
async def _resume(office, args):
    if not args or not args[0].lstrip("#").isdigit():
        return office.out.show("system", "Usage: /resume N   (/sessions lists them)", "error")
    err = office.resume(int(args[0].lstrip("#")))
    if err:
        return office.out.show("system", err, "error")
    office.out.show("system", f"Resumed session #{office.room.session_id}: {office.prompts} earlier requests. "
                    "Carry on where you left off.", "/resume")


# ---------------- /doctor ----------------

FIXES = {
    "claude": "curl -fsSL https://claude.ai/install.sh | bash   then run `claude` once to sign in",
    "agy": "curl -fsSL https://antigravity.google/cli/install.sh | bash   then run `agy` once to sign in",
    "codex": "brew install --cask codex   then `codex login`",
    "fm": "needs macOS 27 with Apple Intelligence on; then `sudo fm license`",
    "ollama": "brew install --cask ollama   then `ollama pull gemma4`",
}


async def _sh(*argv, stdin=None, timeout=30) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.PIPE if stdin else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await asyncio.wait_for(proc.communicate(stdin.encode() if stdin else None), timeout)
        return proc.returncode, out.decode(errors="replace")
    except (OSError, asyncio.TimeoutError) as e:
        return 1, str(e) or "timed out"


async def _check_login(name: str) -> tuple[bool, str]:
    a = AGENTS[name]
    if name == "claude":
        rc, out = await _sh(a.binary, "auth", "status")
        ok = '"loggedIn": true' in out
        return ok, "signed in" if ok else "not signed in: run `claude` and log in"
    if name == "gpt":
        rc, out = await _sh(a.binary, "login", "status")
        return rc == 0, _cut(out, 60) if rc == 0 else "not signed in: run `codex login`"
    if name == "gemini":
        q = await a.quota()
        return bool(q), (q or "not signed in: run `agy` and sign in")
    if name == "ollama":
        names = await a.list_models()
        if not names:
            v = await a.version()
            return False, ("running, but no models: `ollama pull gemma4`" if "not running" not in v
                           else "not running: open the Ollama app")
        return True, f"running · {len(names)} models · default {await a.resolve_model()}"
    if name == "fm":
        if not shutil.which(a.binary):
            return a.available, "using bin/fm-ask (Apple's fm CLI not found)"
        rc, out = await _sh(a.binary, "respond", "--no-stream", "-i", "Reply with one word.",
                            stdin="Say ok", timeout=90)
        out = re.sub(r"\x1b\[[0-9;]*m", "", out).strip()
        if rc == 0 and not out.startswith("Error"):
            return True, "on-device model answers"
        return False, _cut(out, 90) + "   (license? run `sudo fm license`)"
    return a.available, ""


async def doctor_report(office) -> tuple[str, bool]:
    rows: list[tuple[bool | None, str, str]] = []      # None = just information
    add = lambda ok, label, detail="": rows.append((ok, label, detail))
    add(sys.version_info >= (3, 11), "python", sys.version.split()[0])
    try:
        add(True, "textual", importlib.metadata.version("textual"))
    except importlib.metadata.PackageNotFoundError:
        add(False, "textual", "missing: .venv/bin/pip install -r requirements.txt")
    names = list(AGENTS)
    logins = await asyncio.gather(*(_check_login(n) if AGENTS[n].available else _none2() for n in names))
    for n, (ok, detail) in zip(names, logins):
        a = AGENTS[n]
        if not a.available:
            add(False, f"{n} ({a.binary})", "not installed: " + FIXES.get(a.binary, ""))
        else:
            add(ok, f"{n} ({a.binary})", detail)
    p = office.project
    add(None, "project", f"{p.root}" + (f" · git {p.branch()}" if p.is_git else " · not a git repo (write mode off)"))
    if p.error:
        add(False, ".office.toml", p.error)
    add(None, "test command", p.test_cmd or "none (set `test = \"…\"` in .office.toml, or /test <cmd>)")
    add(config.VAULT_DIR.parent.is_dir(), "vault", str(config.VAULT_DIR) if config.VAULT_DIR.parent.is_dir()
        else f"{config.VAULT_DIR.parent} doesn't exist: set VAULT_DIR in config_local.py")
    add(bool(shutil.which("office")), "office command",
        shutil.which("office") or "not on PATH: cp bin/office ~/.local/bin/")
    try:
        import pypdf  # noqa: F401
        add(True, "PDF reading", "pypdf")
    except ImportError:
        add(False, "PDF reading", "pypdf missing: .venv/bin/pip install pypdf")
    add(bool(shutil.which("git")), "git", "for write mode, /review and /race")
    add(bool(shutil.which("sandbox-exec")) or not config.TEST_SANDBOX, "test sandbox",
        "sandbox-exec" if shutil.which("sandbox-exec") else "sandbox-exec missing: tests run unsandboxed")
    icon = {True: "✓", False: "✗", None: "·"}
    lines = [f"{icon[ok]} {label:<18}{detail}" for ok, label, detail in rows]
    bad = sum(1 for ok, _, _ in rows if ok is False)
    lines += ["", "All good." if not bad else f"{bad} thing{'s' * (bad > 1)} to fix (✗ above)."]
    return "\n".join(lines), not bad


async def _none2():
    return False, ""


@command("doctor", "/doctor", "Check every CLI, login and setting, and say how to fix what's broken",
         aliases=("check", "setup"))
async def _doctor(office, args):
    office.out.status("checking setup")
    text, ok = await doctor_report(office)
    office.out.show("system", text, "/doctor")


# ---------------- projects and write mode ----------------

@command("cd", "/cd [folder]", "Show or change the project folder the agents work in", aliases=("project",),
         idle_only=True)
async def _cd(office, args):
    if args:
        err = office.set_project(os.path.expanduser(" ".join(args)))
        if err:
            return office.out.show("system", err, "error")
    p = office.project
    dirty = p.dirty() if p.is_git else []
    s = p.settings
    lines = [f"project   {p.root}",
             f"git       {p.branch() + (f' · {len(dirty)} uncommitted' if dirty else ' · clean') if p.is_git else 'no (write mode, /review and /race need git)'}",
             f"settings  {'.office.toml: ' + ', '.join(sorted(s)) if s else 'none (.office.toml)'}",
             f"briefs    {', '.join(b for b in project.BRIEF_FILES if (p.root / b).is_file()) or 'none (AGENTS.md / CLAUDE.md)'}",
             f"tests     {p.test_cmd or 'none'}",
             f"write     {'ON' if office.write else 'off'}"]
    if p.error:
        lines.append(f"error     {p.error}")
    office.out.show("system", "\n".join(lines), "/cd")


@command("write", "/write [on|off]", "Write mode: agents edit their own copy of the repo; you apply what you like",
         idle_only=True)
async def _write(office, args):
    if not args:
        pend = office.bench.pending if office.bench else {}
        return office.out.show("system", f"Write mode is {'ON' if office.write else 'off'} in {office.project.root}."
                               + (f"\nWaiting: " + ", ".join(f"{n} ({c.stat})" for n, c in pend.items()) if pend else "")
                               + "\n/write on|off", "/write")
    on = args[0].lower() in ("on", "yes", "true", "1")
    err = office.set_write(on)
    if err:
        return office.out.show("system", err, "error")
    office.out.show("system", (
        "Write mode ON. Each agent works in its own git worktree (a private copy of HEAD), so your "
        "files don't change until you /apply." + (f" Tests: `{office.test_cmd}` runs after every change."
                                                if office.test_cmd else " Tip: /test <command> so changes get tested.")
        + (" Note: you have uncommitted changes; agents start from your last commit." if office.project.dirty() else ""))
        if on else "Write mode off: agents are read-only again.", "/write")


def _pending(office):
    return office.bench.pending if office.bench else {}


@command("diff", "/diff [agent]", "Show a change waiting to be applied (or list them)", aliases=("changes",))
async def _diff(office, args):
    pend = _pending(office)
    if not pend:
        return office.out.show("system", "No changes waiting.", "/diff")
    name = args[0].lstrip("@").lower() if args else (next(iter(pend)) if len(pend) == 1 else None)
    if not name:
        return office.out.show("system", "\n".join(f"{n:<8}{c.stat}" for n, c in pend.items())
                               + "\n\n/diff <agent> to read one.", "/diff")
    ch = pend.get(name)
    if not ch:
        return office.out.show("system", f"No change from {name}. Waiting: {', '.join(pend)}", "error")
    text = ch.diff if len(ch.diff) <= 40_000 else ch.diff[:40_000] + "\n…(cut; full diff in Outputs)"
    office.out.show("system", text or "(empty)", f"/diff {name} · {ch.stat}")


@command("apply", "/apply [agent]", "Apply a waiting change to your files (not committed)", idle_only=True)
async def _apply(office, args):
    try:
        msg = office.apply(args[0].lstrip("@").lower() if args else None)
    except RuntimeError as e:
        return office.out.show("system", str(e), "error")
    office.out.show("system", msg + " /review to have another model check it.", "/apply")


@command("reject", "/reject [agent]", "Drop a waiting change (or all of them)", aliases=("drop",), idle_only=True)
async def _reject(office, args):
    try:
        msg = office.reject(args[0].lstrip("@").lower() if args and args[0] != "all" else None)
    except RuntimeError as e:
        return office.out.show("system", str(e), "error")
    office.out.show("system", msg, "/reject")


@command("test", "/test [command]", "Run the project's tests, or set the test command for this session",
         idle_only=True)
async def _test(office, args):
    if args:
        office.project.settings["test"] = " ".join(args)
        office.out.refresh()
        return office.out.show("system", f"Test command for this session: `{office.test_cmd}`. To keep it, add "
                               f"test = \"{office.test_cmd}\" to {office.project.root}/.office.toml.", "/test")
    if not office.test_cmd:
        return office.out.show("system", "No test command. /test <command>, or test = \"…\" in .office.toml.",
                               "error")
    office.out.status(f"running {office.test_cmd}")
    status, tail, secs = await project.run_tests(office.test_cmd, office.project.root)
    office.out.show("system", f"{'✓ passed' if status == 'passed' else '✗ ' + status} in {secs:.0f}s\n\n{tail}",
                    "/test" if status == "passed" else "error")


@command("review", "/review [agent…] [ref]", "Another model reviews your uncommitted changes (or a ref, or the last commit)",
         models=True)
async def _review(office, args):
    agents = [a.lstrip("@").lower() for a in args if a.lstrip("@").lower() in AGENTS]
    refs = [a for a in args if a.lstrip("@").lower() not in AGENTS]
    bad = [a for a in agents if a not in office.roster]
    if bad:
        return office.out.show("system", f"Not available: {', '.join(bad)}", "error")
    try:
        await office.review(agents, refs[0] if refs else None)
    except RuntimeError as e:
        office.out.show("system", str(e), "error")


@command("race", "/race <task>", "Best of 3: every agent tries the task in its own copy; tests pick the winner",
         models=True, aliases=("best",))
async def _race(office, args):
    if not args:
        return office.out.show("system", "Usage: /race <task>   (needs a git project; /cd into one)", "error")
    await office.race(" ".join(args))


# ---------------- staff ----------------

STAFF_USAGE = """/staff                                   list the staff
/staff add ollama NAME MODEL             another local Ollama model as its own seat
/staff add api NAME URL MODEL [--key-env VAR]
                                         an OpenAI-compatible API (OpenRouter, Groq, LM Studio…)
/staff add cli NAME [--local] -- COMMAND   any CLI: prompt on stdin, or {prompt} in the command
/staff remove NAME
Options for add: --good-at "what it's good at"   --can-manage
API keys: use the + button in the dashboard (saved to the macOS Keychain), or --key-env VAR.
Never type a key into a command."""


def _flag(args: list[str], name: str, has_value=True):
    if name not in args:
        return None
    i = args.index(name)
    val = args[i + 1] if has_value and i + 1 < len(args) else True
    del args[i: i + (2 if has_value else 1)]
    return val


@command("staff", "/staff [add|remove …]", "List, add or remove staff: Ollama models, APIs, any AI CLI",
         idle_only=True, aliases=("hire",))
async def _staff(office, args):
    if not args:
        lines = [f"{n:<10}{a.tier:<7}{type(a).__name__.replace('Agent', '').lower():<9}"
                 f"{(a.model or 'default'):<24}{'added' if a.custom else 'built-in'}"
                 f"{'' if a.available else '  (not available)'}" for n, a in AGENTS.items()]
        return office.out.show("system", "\n".join(lines) + "\n\n" + STAFF_USAGE, "/staff")
    sub, rest = args[0].lower(), list(args[1:])
    if sub in ("remove", "rm", "fire"):
        if not rest:
            return office.out.show("system", "Usage: /staff remove NAME", "error")
        err = office.remove_staff(rest[0].lstrip("@").lower())
        return office.out.show("system", err or f"{rest[0]} removed.", "error" if err else "/staff")
    if sub != "add":
        return office.out.show("system", STAFF_USAGE, "error")
    command_part = None
    if "--" in rest:
        i = rest.index("--")
        command_part, rest = " ".join(shlex.quote(x) if " " in x else x for x in rest[i + 1:]), rest[:i]
    good = _flag(rest, "--good-at")
    key_env = _flag(rest, "--key-env")
    manage = bool(_flag(rest, "--can-manage", has_value=False))
    local = bool(_flag(rest, "--local", has_value=False))
    if any(a.startswith("--key") for a in rest) or any(re.match(r"(sk|gsk|or)-[A-Za-z0-9]{10,}", a) for a in rest):
        return office.out.show("system", "Don't put API keys in commands. Use the + button (Keychain) or "
                               "--key-env VAR.", "error")
    if not rest or rest[0] not in KINDS:
        return office.out.show("system", STAFF_USAGE, "error")
    kind = rest[0]
    spec = {"kind": kind, "name": rest[1].lower() if len(rest) > 1 else "", "strengths": good,
            "can_manage": manage}
    if kind == "ollama":
        spec["model"] = rest[2] if len(rest) > 2 else None
    elif kind == "api":
        if len(rest) < 4:
            return office.out.show("system", "Usage: /staff add api NAME URL MODEL [--key-env VAR]", "error")
        spec.update(base=rest[2], model=rest[3], key=f"env:{key_env}" if key_env else None)
    else:
        if not command_part:
            return office.out.show("system", "Usage: /staff add cli NAME [--local] -- COMMAND", "error")
        spec.update(command=command_part, local=local)
    err = office.add_staff(spec)
    if err:
        return office.out.show("system", err, "error")
    a = AGENTS[spec["name"]]
    office.out.show("system", f"{a.name} joined ({kind}, {a.tier}{', can manage' if a.can_manage else ''}). "
                    f"Try @{a.name} hello." + ("" if a.available else "  (but it isn't available yet)"), "/staff")


# keep the menu tidy: housekeeping commands last
for _name in ("clear", "end", "quit"):
    REGISTRY[_name] = REGISTRY.pop(_name)
