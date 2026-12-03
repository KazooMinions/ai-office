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
import shlex
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Awaitable, Callable

import config
import state as st
from adapters import AGENTS, AgentError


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
    if line.startswith("@"):
        name, _, msg = line[1:].partition(" ")
        return "mention", name.lower(), [msg.strip()]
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
        if name not in AGENTS:
            say(f"No agent called @{name}. Agents: " + ", ".join(f"@{n}" for n in AGENTS), "error")
            return None
        if name not in office.roster:
            say(f"@{name} isn't installed. /agents shows who's available.", "error")
            return None
        if not args[0]:
            say(f"Usage: @{name} <message>", "error")
            return None
        return await _busy(office, office.direct(name, args[0]))
    return await _busy(office, office.handle(args[0]))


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
You talk to the manager (now: {office.manager_name}). It splits your request into tasks, hands
them to the staff, reviews what comes back, and answers you. Only the manager writes to you:
staff results are folded (click ▶ to open them) and their code is saved to Outputs.

HOW TO
  Ask anything            Type it and press Enter.
  Ask one AI directly     @claude, @gemini, @gpt or @fm, then your message.
  Change the manager      Drag a staff name (the ⠿ handle) onto the MANAGER SEAT box,
                          or type /manager gemini. The AI OFFICE title takes its color:
                          claude orange · gemini blue · gpt white. fm can't manage.
  Pick a model            Use the dropdown left of each name. Choices are saved and come
                          back next time; /models check greys out the ones that fail.
  Keep notes private      Private notes only go to fm on its on-device "system" model.
                          A cloud call that quotes them is blocked. See /privacy.
  Stop                    Esc stops the current run. Free commands still work mid-run.
  Keys                    Ctrl+E save minutes & quit · Ctrl+Q quit · Ctrl+B side panel ·
                          Ctrl+L clear feed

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
    hits = office.room.last_limit_errors()
    if hits:
        lines.append("")
        lines += [f"limit · {h['agent']} at {datetime.fromtimestamp(h['ts']):%d %b %H:%M}: "
                  f"{_cut(h['error'], 110)}" for h in hits]
    lines += ["", "Counts are what this office measured. The CLIs don't report how much of your",
              "subscription is left; API-equiv is Claude's own estimate of what the call would cost."]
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
        "", "## Staff", *[f"- {n}: {config.STRENGTHS[n]}" for n in office.roster],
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
    office.room.end(office.manager.session_id, str(path) if path else None)
    office.out.show("system", f"Minutes saved to {path}" if path else "Nothing to minute. Bye.", "/end")
    return "quit"


@command("quit", "/quit", "Quit without minutes", aliases=("exit", "q"))
async def _quit(office, args):
    office.room.end(office.manager.session_id, None)
    return "quit"
