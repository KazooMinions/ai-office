#!/usr/bin/env python3
"""AI Office: you + Claude (manager) + Claude/Gemini/GPT workers in one room.

    python3 office.py

Type a prompt and the manager plans, delegates, reviews and reports back.
  @gemini <msg>   ask one agent directly (also @claude, @gpt), bypassing the manager
  /help           list commands (they live in commands.py)
"""
import asyncio
import hashlib
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import config
from adapters import AGENTS, AgentError, make_manager
import state as st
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


def manager_intro(roster: list[str]) -> str:
    lines = "\n".join(f"- {n} (tier: {AGENTS[n].tier}): {config.STRENGTHS[n]}" for n in roster)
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
        self.privacy = Privacy()
        for name, model in self.state["models"].items():
            if name in AGENTS:
                AGENTS[name].model = model or None
        AGENTS["fm"].sync_tier()                 # pcc leaves the Mac: cloud tier
        AGENTS["claude"].deny = self.privacy.deny_rules()
        self.roster = [n for n, a in AGENTS.items() if a.available]
        self.manager_name = self.state["manager"]
        if self.manager_name not in self.roster or not AGENTS[self.manager_name].can_manage:
            self.manager_name = "claude"
        self.manager = make_manager(self.manager_name)
        self.seen = 0            # last room message id the manager has been shown
        self.prompts = 0
        self.max_rounds = config.MAX_ROUNDS
        self.busy = False        # True while a request, @mention or model-calling command runs
        self.request_id = None   # messages.id of the latest request, for /tasks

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

    # ---- seats and models ----
    def set_manager(self, name: str) -> str | None:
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
        self.state["manager"] = name
        st.save(self.state)
        self.room.post("system", "note", f"{name} is now the manager.")
        self.out.refresh()
        return None

    def set_model(self, name: str, model: str | None):
        AGENTS[name].model = model or None
        if name == "fm":
            AGENTS["fm"].sync_tier()
        if name == self.manager_name:
            self.manager.model = model or None
        self.state["models"][name] = model or None
        st.save(self.state)
        self.out.refresh()

    async def model_options(self, name: str) -> list[str]:
        cached = self.state["model_lists"].get(name)
        if cached:
            return cached
        opts = await AGENTS[name].list_models()
        if opts:
            self.state["model_lists"][name] = opts
            st.save(self.state)
        return opts

    # ---- outputs: long code blocks become files, the feed shows a pointer ----
    FENCE = re.compile(r"```([\w+.#-]*)[^\n]*\n(.*?)```", re.S)
    EXT = {"python": "py", "py": "py", "javascript": "js", "js": "js", "typescript": "ts", "ts": "ts",
           "html": "html", "css": "css", "json": "json", "bash": "sh", "sh": "sh", "zsh": "sh",
           "swift": "swift", "markdown": "md", "md": "md", "c": "c", "cpp": "cpp", "c++": "cpp",
           "java": "java", "rust": "rs", "go": "go", "sql": "sql", "yaml": "yml", "toml": "toml"}

    def extract_outputs(self, agent: str, text: str) -> tuple[str, list[str]]:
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
            else:
                before = text[max(0, m.start() - 200): m.start()]
                names = re.findall(r"[\w-]+\.(?:py|js|ts|html|css|json|sh|swift|md|c|cpp|java|rs|go|"
                                   r"sql|yml|yaml|toml|txt)\b", before)
                ext = self.EXT.get(m.group(1).lower(), "txt")
                fname = names[-1] if names else f"{agent}-{len(self.room.outputs()) + 1}.{ext}"
                folder = config.OUTPUTS_DIR / f"session-{self.room.session_id}"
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
        if self.manager.persistent:
            new = render(self.room.since(self.seen))
            head = manager_intro(self.roster) + "\n\n" if self.manager.session_id is None else ""
        else:                                  # stateless CLI: resend the room every turn
            new = render(self.room.since(0), 40_000)
            head = manager_intro(self.roster) + "\n\n"
        self.seen = self.room.last_id()
        text = (f"{head}## New in the room\n{new}\n\n## Now\n{instruction}\n"
                f"(Round cap for this request: {self.max_rounds}.)")
        self.out.status("manager thinking")
        self.out.agent("manager", "working", "thinking")
        try:
            reply = await self.call("manager", purpose, self.manager, text, raw=True,
                                    timeout=config.MANAGER_TIMEOUT_S)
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
        self.out.agent("manager", "idle")
        return plan

    async def run_worker(self, name: str, spec, prompt: str, rnd: int, latest: dict):
        task, see = (spec, []) if isinstance(spec, str) else (spec.get("task", ""), spec.get("see", []))
        ctx = [f"The user's request:\n{prompt}"]
        ctx += [f"Latest result from {s}:\n{latest[s]}" for s in see if s in latest]
        t0 = time.time()
        tid = self.room.add_task(self.request_id, rnd, name, task)
        self.out.agent(name, "working", task)
        try:
            out = await self.call(name, "task", AGENTS[name], task, "\n\n".join(ctx))
            mid = self.room.post(name, "result", out, rnd)
            self.room.finish_task(tid, "done", mid)
            shown, files = self.extract_outputs(name, out)
            self.out.show(name, shown, f"round {rnd} · {time.time() - t0:.0f}s"
                          + (f" · {', '.join(files)}" if files else ""))
            self.out.agent(name, "done", f"round {rnd} · {time.time() - t0:.0f}s")
            latest[name] = out
        except AgentError as e:
            mid = self.room.post(name, "error", str(e), rnd)
            self.room.finish_task(tid, "error", mid)
            self.out.show(name, str(e), "error")
            self.out.agent(name, "error", str(e))
        except asyncio.CancelledError:
            self.room.finish_task(tid, "stopped")
            raise

    def is_private(self, text: str) -> set[str]:
        return self.privacy.leaks(text) if self.privacy.enabled else set()

    async def handle(self, prompt: str):
        hits = self.is_private(prompt)
        if hits and AGENTS[self.manager_name].tier == "cloud":
            self.room.post("you", "prompt", prompt, private=True)
            self.out.show("system", f"That request contains text from {', '.join(sorted(hits))} (private), "
                          f"so the cloud manager can't see it. Ask @fm (on-device) instead, or "
                          f"/privacy off for this session.", "error")
            return
        self.prompts += 1
        self.request_id = self.room.post("you", "prompt", prompt)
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
                self.room.post("manager", "final", final)
                shown, _ = self.extract_outputs(self.manager_name, final)
                self.out.show("manager", shown, "final")
                return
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
            await asyncio.gather(*(self.run_worker(k, v, prompt, rnd, latest) for k, v in tasks.items()))
            last = rnd >= self.max_rounds
            instruction = (f"Review round {rnd}'s results. " +
                           ("That was the last allowed round, so finish now." if last
                            else "Run another round only if it clearly adds something; otherwise finish."))

    async def direct(self, name: str, msg: str):
        private = bool(self.is_private(msg))
        self.request_id = self.room.post("you", "prompt", f"@{name} {msg}", private=private)
        ctx = render(self.room.since(0), config.TRANSCRIPT_CHARS,
                     show_private=AGENTS[name].tier == "local")
        self.out.status(f"{name} working")
        self.out.agent(name, "working", msg)
        t0 = time.time()
        tid = self.room.add_task(self.request_id, 0, name, msg)
        try:
            out = await self.call(name, "direct", AGENTS[name], msg, "Room transcript so far:\n" + ctx)
            mid = self.room.post(name, "result", out, private=private)   # replies about private notes stay private
            self.room.finish_task(tid, "done", mid)
            shown, _ = self.extract_outputs(name, out)
            self.out.show(name, shown, "direct")
            self.out.agent(name, "done", f"direct · {time.time() - t0:.0f}s")
        except AgentError as e:
            mid = self.room.post(name, "error", str(e))
            self.room.finish_task(tid, "error", mid)
            self.out.show(name, str(e), "error")
            self.out.agent(name, "error", str(e))
        except asyncio.CancelledError:
            self.room.finish_task(tid, "stopped")
            raise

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
        try:
            if asyncio.run(dispatch(office, line)) == "quit":
                return
        except KeyboardInterrupt:
            office.busy = False
            office.room.post("system", "note", "stopped by the user")
            print(f"\n{GREY}stopped. /end to save minutes and quit.{RESET}")


if __name__ == "__main__":
    if len(sys.argv) > 1:      # one-shot: python3 office.py "prompt"
        o = Office()
        asyncio.run(o.handle(" ".join(sys.argv[1:])))
    else:
        main()
