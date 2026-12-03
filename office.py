#!/usr/bin/env python3
"""AI Office: you + Claude (manager) + Claude/Gemini/GPT workers in one room.

    python3 office.py

Type a prompt and the manager plans, delegates, reviews and reports back.
  @gemini <msg>   ask one agent directly (also @claude, @gpt), bypassing the manager
  /help           list commands (they live in commands.py)
"""
import asyncio
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import config
from adapters import AGENTS, AgentError, make_manager
from room import Room, render

RESET, BOLD, DIM, GREY, RED = "\033[0m", "\033[1m", "\033[2m", "\033[38;5;245m", "\033[38;5;203m"
COLORS = {"you": BOLD, "manager": "\033[1;38;5;173m", "system": GREY,
          **{n: a.color for n, a in AGENTS.items()}}


def show(speaker: str, text: str, kind: str = ""):
    label = speaker + (f" · {kind}" if kind else "")
    if kind == "error":
        text = f"{RED}{text}{RESET}"
    print(f"\n{COLORS.get(speaker, '')}▌{label}{RESET}\n{text}", flush=True)


def status(text: str):
    print(f"{DIM}  … {text}{RESET}", flush=True)


class ConsoleSink:
    """Where Office sends its output. The dashboard (tui.py) supplies its own sink."""
    def show(self, speaker, text, kind=""): show(speaker, text, kind)
    def status(self, text): status(text)
    def agent(self, name, state, detail=""): pass   # idle | working | done | error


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
If the request is simple enough to answer yourself, finish straight away."""


def manager_intro(roster: list[str]) -> str:
    lines = "\n".join(f"- {n}: {config.STRENGTHS[n]}" for n in roster)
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
        self.manager = make_manager()
        self.roster = [n for n, a in AGENTS.items() if a.available]
        self.seen = 0            # last room message id the manager has been shown
        self.prompts = 0
        self.max_rounds = config.MAX_ROUNDS
        self.busy = False        # True while a request, @mention or model-calling command runs
        self.request_id = None   # messages.id of the latest request, for /tasks

    async def call(self, who: str, purpose: str, agent, *args, **kw):
        """Every CLI call goes through here so /usage can meter it."""
        t0 = time.time()
        try:
            r = await agent.ask(*args, **kw)
        except AgentError as e:
            self.room.record_call(who, purpose, time.time() - t0, False, error=str(e))
            raise
        self.room.record_call(who, purpose, time.time() - t0, True, getattr(r, "in_tokens", None),
                              getattr(r, "out_tokens", None), getattr(r, "cost_usd", None))
        return r

    async def ask_manager(self, instruction: str, purpose: str = "plan") -> dict:
        new = render(self.room.since(self.seen))
        self.seen = self.room.last_id()
        head = manager_intro(self.roster) + "\n\n" if self.manager.session_id is None else ""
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
            self.out.show(name, out, f"round {rnd} · {time.time() - t0:.0f}s")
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

    async def handle(self, prompt: str):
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
                self.out.show("manager", final, "final")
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
        self.request_id = self.room.post("you", "prompt", f"@{name} {msg}")
        ctx = render(self.room.since(0), config.TRANSCRIPT_CHARS)
        self.out.status(f"{name} working")
        self.out.agent(name, "working", msg)
        t0 = time.time()
        tid = self.room.add_task(self.request_id, 0, name, msg)
        try:
            out = await self.call(name, "direct", AGENTS[name], msg, "Room transcript so far:\n" + ctx)
            mid = self.room.post(name, "result", out)
            self.room.finish_task(tid, "done", mid)
            self.out.show(name, out, "direct")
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
        new = render(self.room.since(self.seen))
        self.seen = self.room.last_id()
        head = manager_intro(self.roster) + "\n\n" if self.manager.session_id is None else ""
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
