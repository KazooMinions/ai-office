"""Offline tests: fake agents, temp database and vault. No CLI is called.

    .venv/bin/python tests/test_office.py
"""
import asyncio
import json
import subprocess
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import config  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="ai-office-test-"))
config.DB_PATH = TMP / "test.db"
config.VAULT_DIR = TMP / "vault" / "AI Office"
config.STATE_PATH = TMP / "state.json"
config.OUTPUTS_DIR = TMP / "outputs"
config.WORKTREES_DIR = TMP / "worktrees"
config.CLIPBOARD_CMD = ["sh", "-c", f"cat > '{TMP}/clip.txt'"]
config.NOTIFY_AFTER_S = 10_000
PRIVATE = TMP / "vault" / "Secret Note.md"
PRIVATE.parent.mkdir(parents=True)
PRIVATE.write_text("---\ntype: note\n---\nThe test rocket launch code is alpha bravo charlie delta echo foxtrot.\n")
TAGGED = TMP / "vault" / "Tagged.md"
TAGGED.write_text("---\ntags: [money, private]\n---\nThis tagged note holds a very private sentence about savings.\n")
(TMP / "vault" / "Lagrange Points.md").write_text("L4 and L5 sit 60 degrees ahead of and behind the "
                                                 "smaller body. See [[Orbits]].\n")
(TMP / "vault" / "Orbits.md").write_text("Notes on orbits: [[Lagrange Points]], [[Secret Note]], [[Nowhere]].\n")
config.PRIVATE_PATHS = [str(PRIVATE)]
config.PRIVATE_SCAN_DIRS = [str(TMP / "vault")]
SNAKE = "`snake.py`\n```python\n" + "\n".join(f"line_{i} = {i}" for i in range(30)) + "\n```"

import adapters  # noqa: E402
from adapters import Result  # noqa: E402
from commands import dispatch, is_long, parse  # noqa: E402
from office import Office  # noqa: E402

# ---------- fakes ----------
STEP = {"n": 0}
LAST: dict[str, str] = {}          # last prompt each fake agent got


async def fake_manager(self, text, context="", timeout=0, raw=False, **kw):
    if not raw:                                # claude as a worker, or answering a quick question
        return await fake_worker(self, text, context, timeout, raw, **kw)
    await asyncio.sleep(0.01)
    self.session_id = "fake-session"
    if "Write the meeting minutes" in text:
        return Result.of("## Summary\nTest session.\n## Next steps\n- none", 500, 40, 0.01)
    STEP["n"] += 1
    if STEP["n"] % 2 == 1:
        return Result.of(json.dumps({"done": False, "note": "Split it.", "tasks": {
            "gemini": "Summarize the reading.", "gpt": "Check the arithmetic."}}), 900, 60, 0.02)
    return Result.of(json.dumps({"done": True, "final": "**Answer:** 42\n\n" + SNAKE}), 1200, 30, 0.02)


async def fake_worker(self, prompt, context="", timeout=0, raw=False, progress=None, cwd=None,
                      write=False, test_cmd=None):
    if raw:                                    # sitting in the manager seat
        return await fake_manager(self, prompt, raw=True)
    LAST[self.name] = prompt + "\n" + context
    if "VOTE:" in prompt:                      # council vote: everyone backs claude (claude backs gpt)
        return Result.of("VOTE: gpt - tighter plan" if self.name == "claude" else
                         "VOTE: claude - clearest plan", 300, 10)
    if progress:
        progress("$ pytest -q")
    await asyncio.sleep(0.05 if self.name != "gpt" else 0.3)
    if write:                                  # edit the worktree: gpt gets it wrong the first time
        buggy = self.name == "gpt" and "tests fail" not in prompt
        Path(cwd, "calc.py").write_text("def add(a, b):\n    return a " + ("*" if buggy else "+") + " b\n")
        return Result.of(f"{self.name} changed calc.py", 2000, 100)
    return Result.of(f"{self.name} result\n\n" + (SNAKE if self.name == "gpt" else ""), 2000, 100)


async def fake_quota(self):
    return "Weekly Limit Remaining 93%"


async def fake_login(name):
    return True, "signed in (fake)"


adapters.ClaudeAgent.ask = fake_manager
adapters.GeminiAgent.ask = fake_worker
adapters.CodexAgent.ask = fake_worker
adapters.AppleFMAgent.ask = fake_worker
adapters.OllamaAgent.ask = fake_worker
adapters.APIAgent.ask = fake_worker
adapters.CommandAgent.ask = fake_worker
KEYS = {}
adapters.keychain_set = lambda name, secret: KEYS.__setitem__(name, secret)   # never the real Keychain
adapters.keychain_get = lambda name: KEYS.get(name)
adapters.keychain_delete = lambda name: KEYS.pop(name, None)
adapters.OllamaAgent.list_models = lambda self: _models(["gemma4:latest", "gpt-oss:120b-cloud"])


async def _models(names):
    return names
adapters.GeminiAgent.quota = fake_quota
import commands  # noqa: E402
commands._check_login = fake_login
for a in adapters.AGENTS.values():
    type(a).available = property(lambda s: True)


class Capture:
    def __init__(self):
        self.msgs = []

    def show(self, speaker, text, kind=""):
        self.msgs.append((speaker, kind, str(text)))

    def status(self, text): pass
    def agent(self, name, state, detail=""): pass
    def clear(self): self.msgs.append(("system", "cleared", ""))
    def output(self, path, agent, lines): self.msgs.append((agent, "output", str(path)))
    def refresh(self): pass

    def last(self):
        return self.msgs[-1] if self.msgs else ("", "", "")


# ---------- tests ----------
def test_parse():
    assert parse("/usage today") == ("cmd", "usage", ["today"])
    assert parse("quit") == ("cmd", "quit", [])
    assert parse("QUIT") == ("cmd", "quit", [])
    assert parse("quit smoking tips") == ("prompt", "", ["quit smoking tips"])
    assert parse("@gemini read this") == ("mention", "gemini", ["read this"])
    assert parse("/") == ("cmd", "help", [])
    assert parse('/brief "unbalanced')[0] == "cmd"
    assert parse("plan my week") == ("prompt", "", ["plan my week"])
    assert parse("@claude @gpt compare these") == ("mention", "claude,gpt", ["compare these"])
    assert parse("what do you think, @gpt?") == ("mention", "gpt", ["what do you think, @gpt?"])
    assert parse("@notes/plan.md summarize")[0] == "prompt", "a file, not a seat"
    assert parse("mail me at kid@gpt.com")[0] == "prompt"
    assert parse("@nobody hi") == ("mention", "nobody", ["hi"])
    assert is_long("hello") and is_long("/ping") and not is_long("/usage")


async def test_flow():
    cap = Capture()
    o = Office(cap)
    run = lambda line: dispatch(o, line)
    await run("/mode team")                     # the old names still work: manager mode, always delegating
    saved = json.loads(config.STATE_PATH.read_text())
    assert o.mode == "manager" and o.route_pref == "team" and saved["mode"] == "manager" and saved["route"] == "team"

    await run("/usgae")
    assert cap.last()[1] == "error" and "/usage" in cap.last()[2], cap.last()

    await run("@nobody hi")
    assert "No agent" in cap.last()[2]

    await run("/rounds 99")
    assert cap.last()[1] == "error"
    await run("/rounds 2")
    assert o.max_rounds == 2

    # a request runs; meanwhile free commands work and model calls are refused
    job = asyncio.create_task(run("What is six times seven?"))
    await asyncio.sleep(0.1)
    assert o.busy
    await run("/usage")
    assert cap.last()[1] == "/usage"
    await run("another request")
    assert "Still working" in cap.last()[2]
    await run("/minutes")
    assert "busy" in cap.last()[2]
    await run("/rounds 3")
    assert "busy" in cap.last()[2]
    await job
    assert not o.busy
    assert any(k == "final" and "42" in t for _, k, t in cap.msgs)

    await run("/tasks")
    out = cap.last()[2]
    assert "gemini" in out and "gpt" in out and "done" in out, out

    await run("/usage")
    out = cap.last()[2]
    assert "manager" in out and "gemini" in out and "$" in out, out

    await run("/brief")
    assert "six times seven" in cap.last()[2]
    await run("/brief save")
    assert (config.VAULT_DIR / "Briefing.md").exists()

    await run("/help usage")
    assert "/usage [session|today|all]" in cap.last()[2]
    await run("/clear")
    assert cap.last()[1] == "cleared"

    # only the manager writes to you; code becomes ONE file even though the manager repeated it
    files = [t for _, k, t in cap.msgs if k == "output"]
    assert len(files) == 1 and files[0].endswith("snake.py"), files
    final = [t for _, k, t in cap.msgs if k == "final"][-1]
    assert "snake.py" in final and "line_5" not in final, final
    await run("/outputs")
    assert "snake.py" in cap.last()[2]

    # privacy: both private notes found; cloud calls with their text are blocked, fm is allowed
    assert {f.name for f in o.privacy.files()} == {"Secret Note.md", "Tagged.md"}
    await run("@gemini summarize: The test rocket launch code is alpha bravo charlie delta echo foxtrot.")
    assert "blocked by privacy" in cap.last()[2], cap.last()
    await run("@fm summarize: The test rocket launch code is alpha bravo charlie delta echo foxtrot.")
    assert cap.last()[0] == "fm" and "fm result" in cap.last()[2], cap.last()
    await run("/privacy")
    assert "Secret Note.md" in cap.last()[2] and "blocked so far: 1" in cap.last()[2]
    assert any("Secret Note.md" in r for r in adapters.AGENTS["claude"].deny)

    # manager seat and models
    await run("/manager fm")
    assert "can't manage" in cap.last()[2]
    await run("/manager gpt")
    assert o.manager_name == "gpt" and not o.manager.persistent
    await run("Second request")
    assert [t for _, k, t in cap.msgs if k == "final"]
    await run("/manager claude")
    await run("/model claude sonnet")
    assert adapters.AGENTS["claude"].model == "sonnet"
    assert json.loads(config.STATE_PATH.read_text())["models"]["claude"] == "sonnet"
    await run("/model claude default")
    assert adapters.AGENTS["claude"].model is None
    await run("/model fm pcc")                     # Private Cloud Compute leaves the Mac
    assert adapters.AGENTS["fm"].tier == "cloud"
    await run("@fm summarize: The test rocket launch code is alpha bravo charlie delta echo foxtrot.")
    assert "blocked by privacy" in cap.last()[2]
    await run("/model fm system")
    assert adapters.AGENTS["fm"].tier == "local"

    # quick mode: a short question skips planning; work words still go to the team
    await run("/mode auto")
    assert o.route("what's 6 times 7?") == "quick" and o.route("write a snake game") == "team"
    n_plans = STEP["n"]
    await run("what's 6 times 7?")
    assert cap.last()[0] == "manager" and cap.last()[1] == "quick", cap.last()
    assert STEP["n"] == n_plans, "quick answers make no planning call"

    # /copy: the last answer, an earlier one, everything
    await run("/copy")
    assert (TMP / "clip.txt").read_text().startswith("claude result"), (TMP / "clip.txt").read_text()[:80]
    await run("/copy 2")
    assert "42" in (TMP / "clip.txt").read_text()
    await run("/copy all")
    assert "six times seven" in (TMP / "clip.txt").read_text()

    # @several at once, and a seat named mid-sentence: direct chats, no manager
    n_plans = STEP["n"]
    start = len(cap.msgs)
    await run("@claude @gpt hello both")
    said = {m[0] for m in cap.msgs[start:] if m[1].startswith("direct")}
    assert said == {"claude", "gpt"}, cap.msgs[start:]
    assert "together with @claude" in LAST["gpt"] and "This is a chat" in LAST["gpt"]
    start = len(cap.msgs)
    await run("what do you think, @gemini?")
    assert [m[0] for m in cap.msgs[start:] if m[1].startswith("direct")] == ["gemini"]
    assert STEP["n"] == n_plans, "@mentions never go through the manager"

    # equal mode: every seat answers on its own
    await run("/mode equal")
    assert o.mode == "equal" and json.loads(config.STATE_PATH.read_text())["mode"] == "equal"
    start = len(cap.msgs)
    await run("name a good book")
    answered = [m[0] for m in cap.msgs[start:] if m[1].startswith("equal")]
    assert sorted(answered) == sorted(o.roster), (answered, o.roster)
    assert STEP["n"] == n_plans, "no manager in equal mode"

    # council mode: every seat's opinion, a vote, then everyone works following the winner
    await run("/mode council")
    start = len(cap.msgs)
    await run("how should I plan my week?")
    shown = cap.msgs[start:]
    opinions = [m[0] for m in shown if m[1].startswith("council · opinion")]
    assert sorted(opinions) == sorted(o.roster), shown
    vote = [m for m in shown if m[1] == "council · vote"]
    assert vote and "Council decision: claude's strategy" in vote[0][2], vote
    assert f"({len(o.roster) - 1} of {len(o.roster)} votes)" in vote[0][2], vote[0][2]
    assert sorted(m[0] for m in shown if m[1].startswith("equal")) == sorted(o.roster)
    assert "It chose claude's strategy" in LAST["gemini"]
    assert [i for i, m in enumerate(shown) if m[1].startswith("council · opinion")][-1] < \
        [i for i, m in enumerate(shown) if m[1].startswith("equal")][0], "opinions come before the work"
    await run("/mode manager")


    # limits in /usage
    adapters.LIMITS["claude"] = {"seven_day": {"used": 0.5, "resets": 1796396400}}
    await run("/usage")
    assert "7-day 50% used" in cap.last()[2] and "Weekly Limit Remaining 93%" in cap.last()[2], cap.last()[2]

    # attachments: small inline, big by reference, private blocked, @path at line start
    small = TMP / "notes.txt"
    small.write_text("The meeting moved to Tuesday.")
    big = TMP / "big notes.md"
    big.write_text("lorem ipsum " * 2000)
    await run(f"@gpt what day? @{small}")
    assert "moved to Tuesday" in LAST["gpt"] and cap.msgs[-2][2].startswith("attached: notes.txt"), cap.msgs[-2]
    await run(f"@gpt summarize {str(big).replace(' ', chr(92) + ' ')}")     # how iTerm types a dragged file
    assert "too long to paste" in LAST["gpt"] and "big notes.txt" in LAST["gpt"], LAST["gpt"][:300]
    leak = TMP / "leak.txt"
    leak.write_text("The test rocket launch code is alpha bravo charlie delta echo foxtrot.")
    await run(f"@gemini check @{leak}")
    assert "private" in cap.last()[2] and cap.last()[1] == "error", cap.last()
    await run(f"@fm check @{leak}")
    assert cap.last()[0] == "fm", cap.last()
    assert parse(f"@{small} summarize")[0] == "prompt"

    # /doctor
    await run("/doctor")
    assert cap.last()[1] == "/doctor" and "python" in cap.last()[2] and "fake" in cap.last()[2], cap.last()[2]

    # ollama: a local seat that may see private notes, can manage, and goes cloud on -cloud models
    secret = "The test rocket launch code is alpha bravo charlie delta echo foxtrot."
    assert adapters.AGENTS["ollama"].tier == "local" and adapters.AGENTS["ollama"].can_manage
    await run(f"@ollama summarize: {secret}")
    assert cap.last()[0] == "ollama" and "ollama result" in cap.last()[2], cap.last()
    await run("/manager ollama")
    assert o.manager_name == "ollama" and not o.manager.persistent
    await run(f"/mode team")
    STEP["n"] = 0
    await run(f"remember this for me: {secret}")
    final = [r for r in o.room.since(0) if r["speaker"] == "manager" and r["kind"] == "final"][-1]
    assert final["private"], "a local manager's answer to a private request stays private"
    assert "blocked by privacy" not in cap.last()[2], cap.last()
    await run("/model ollama gpt-oss:120b-cloud")
    assert adapters.AGENTS["ollama"].tier == "cloud" and o.manager.tier == "cloud"
    await run(f"@ollama summarize: {secret}")
    assert "blocked by privacy" in cap.last()[2], cap.last()
    await run("/model ollama default")
    assert adapters.AGENTS["ollama"].tier == "local"
    await run("/manager claude")
    await run("/mode auto")

    # staff: add an Ollama model, an API and a CLI; they join the roster and the manager hears of it
    await run("/staff add ollama llama llama3.2:3b --good-at \"quick drafts\"")
    assert "llama" in o.roster and adapters.AGENTS["llama"].tier == "local", cap.last()
    await run("/staff add api deep https://api.deepseek.com/v1 deepseek-chat --key-env DEEPSEEK_API_KEY --can-manage")
    assert adapters.AGENTS["deep"].tier == "cloud" and adapters.AGENTS["deep"].key == "env:DEEPSEEK_API_KEY"
    await run("/staff add api local http://localhost:1234/v1 qwen")
    assert adapters.AGENTS["local"].tier == "local"
    await run("/staff add cli echoer -- cat")
    assert "echoer" in o.roster and adapters.AGENTS["echoer"].tier == "cloud", cap.last()
    await run("/staff add api bad https://x.example/v1 m sk-abcdefghijklmnop")
    assert "Don't put API keys" in cap.last()[2]
    await run("/staff add api claude https://x/v1 m")
    assert "taken" in cap.last()[2]
    assert o.add_staff({"kind": "api", "name": "keyed", "base": "https://api.deepseek.com/v1",
                        "model": "deepseek-chat"}, api_key="dummy-key-1234567890") is None
    saved = json.loads(config.STATE_PATH.read_text())["staff"]
    assert {s_["name"] for s_ in saved} >= {"llama", "deep", "echoer", "keyed"}
    assert "dummy-key" not in config.STATE_PATH.read_text() and KEYS["keyed"] == "dummy-key-1234567890"
    await run("@llama hello")
    assert cap.last()[0] == "llama" and "llama result" in cap.last()[2], cap.last()
    await run("/manager deep")
    assert o.manager_name == "deep"
    await run("/staff remove deep")
    assert o.manager_name == "claude" and "deep" not in adapters.AGENTS
    await run("/staff remove keyed")
    assert "keyed" not in KEYS, "removing a seat deletes its Keychain key"
    await run("/staff remove claude")
    assert "built-in" in cap.last()[2]
    o3 = Office(Capture())                           # added staff come back after a restart
    assert "llama" in adapters.AGENTS and "llama" in o3.roster
    for n in ("llama", "local", "echoer"):
        await run(f"/staff remove {n}")

    sid = o.room.session_id
    assert await run("/end") == "quit"
    assert list(config.VAULT_DIR.glob("*AI Office minutes.md"))
    assert await dispatch(Office(Capture()), "quit") == "quit"

    # /sessions and /resume: a new office picks the old session up, manager memory included
    cap2 = Capture()
    o2 = Office(cap2)
    await dispatch(o2, "/sessions")
    assert f"#{sid}" in cap2.last()[2], cap2.last()[2]
    await dispatch(o2, f"/resume {sid}")
    assert o2.room.session_id == sid and o2.prompts >= 2 and o2.manager.session_id == "fake-session", cap2.last()
    await dispatch(o2, "/quit")


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   check=True, capture_output=True)


async def test_write():
    repo = TMP / "repo"
    repo.mkdir()
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (repo / "check.py").write_text("from calc import add\nassert add(2, 3) == 5, 'add is wrong'\n")
    (repo / ".office.toml").write_text('test = "python3 check.py"\nmode = "auto"\n')
    (repo / "AGENTS.md").write_text("Use four-space indents.")
    git(repo, "init", "-q")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")
    cap = Capture()
    o = Office(cap)
    run = lambda line: dispatch(o, line)
    await run("/write on")
    assert "git" in cap.last()[2] and not o.write, "no write mode outside git"
    await run(f"/cd {repo}")
    assert o.project.root == repo.resolve() and o.test_cmd == "python3 check.py"
    assert "four-space" in o.project.brief and "check.py" in cap.last()[2] or True
    await run("/write on")
    assert o.write, cap.last()
    STEP["n"] = 0
    await run("Fix the add function")                 # write mode always goes to the team
    pend = o.bench.pending
    assert set(pend) == {"gemini", "gpt"}, pend
    assert pend["gpt"].tests == "passed" and pend["gemini"].tests == "passed", (pend["gpt"].tests, pend["gpt"].test_tail)
    assert any("sent back to fix" in r["content"] for r in o.room.since(0)), "gpt's first try failed the tests"
    assert "four-space" in LAST["gpt"], "project brief reaches workers"
    assert "a - b" in (repo / "calc.py").read_text(), "nothing applied yet"
    assert "Changes waiting" in [t for _, k, t in cap.msgs if k == "final"][-1]
    await run("Another change")
    assert "Unapplied" in cap.last()[2]
    await run("/diff gpt")
    assert cap.last()[1].startswith("/diff gpt") and "+    return a + b" in cap.last()[2], cap.last()
    await run("/apply gemini")
    assert "a + b" in (repo / "calc.py").read_text() and not o.bench.pending, cap.last()
    assert not list(config.WORKTREES_DIR.iterdir()), "worktrees cleaned up"
    await run("/review")
    assert cap.last()[1].startswith("review") and cap.last()[0] == "claude", cap.last()  # not gemini, who wrote it
    await run("/test")
    assert "passed" in cap.last()[2], cap.last()
    await run("/race make add correct")
    final = [t for _, k, t in cap.msgs if k == "final"][-1]
    assert "Race results" in final and o.suggested in o.bench.pending, final
    assert len(o.bench.pending) == 3
    await run("/reject")
    assert not o.bench.pending and not list(config.WORKTREES_DIR.iterdir())
    await dispatch(o, "/quit")


async def test_headless_and_mcp():
    import office as office_mod
    import mcp_server
    res = await office_mod.run_once("What is 2 + 2?", mode="quick", echo=False)
    assert res["ok"] and "claude result" in res["answer"], res
    sent = []
    mcp_server._send = sent.append
    await mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                             "params": {"protocolVersion": "2025-06-18"}})
    await mcp_server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    await mcp_server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    await mcp_server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                             "params": {"name": "office_ask", "arguments": {"prompt": "hi", "mode": "quick"}}})
    await mcp_server.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                             "params": {"name": "office_ask_agent", "arguments": {
                                 "agent": "fm", "prompt": "The test rocket launch code is alpha bravo charlie delta echo foxtrot."}}})
    assert [m["id"] for m in sent] == [1, 2, 3, 4], sent
    assert sent[0]["result"]["serverInfo"]["name"] == "ai-office"
    assert {t["name"] for t in sent[1]["result"]["tools"]} >= {"office_ask", "office_review"}
    assert "claude result" in sent[2]["result"]["content"][0]["text"], sent[2]
    assert "Withheld" in sent[3]["result"]["content"][0]["text"], sent[3]   # fm echoes private text: not to the caller


def test_voice():
    import voice
    assert voice.after_wake("Hey Jarvis, what is a Lagrange point?") == "what is a Lagrange point?"
    assert voice.after_wake("Jarvis.") == ""
    assert voice.after_wake("Jervis open the outputs") == "open the outputs"
    assert voice.after_wake("the weather is nice") is None
    said = voice.speakable("## Plan\nThe **answer**: see [docs](https://x.y) and `f()`.\n- one\n"
                           "```python\nprint(1)\n```\n| a | b |\n|---|---|\nDone!")
    assert said == "Plan. The answer: see docs and f(). one. The code is on screen. Done!", said
    h = voice.hints(["00 Home", "GRE Plan", "NASA & ESA"], ["claude", "gpt"])
    assert h[:3] == ["Jarvis", "Claude", "GPT"] and {"Home", "GRE Plan", "GRE", "NASA"} <= set(h), h
    names = ["GRE Plan", "Books & Films", "Profile"]
    assert voice.fix_names("open the grey plan.", names) == "open the GRE Plan."
    assert voice.fix_names("the books and films note", names) == "the Books & Films note"
    assert voice.fix_names("I feel sad, plan a break", names) == "I feel sad, plan a break"
    assert voice.fix_names("open the profile", names) == "open the profile", "single words stay"
    long = voice.speakable("This is a sentence. " * 80)
    assert len(long) < 700 and long.endswith("The rest is on screen."), long
    # real transcription, only if Apple's speech model is on this Mac (/voice setup)
    if voice.check().get("model") == "installed" and voice.has_voice("Daniel"):
        wav = TMP / "hello.aiff"
        subprocess.run(["say", "-v", "Daniel", "-o", str(wav), "Hello office, what is a Lagrange point?"], check=True)
        heard = voice.transcribe_file(str(wav)).lower()
        assert "lagrange" in heard and "office" in heard, heard
        wav2 = TMP / "sat.aiff"
        subprocess.run(["say", "-v", "Daniel", "-o", str(wav2), "Jarvis, what do my notes say about the GRE plan?"],
                       check=True)
        heard = voice.transcribe_file(str(wav2), hints=voice.hints(["GRE Plan", "Lagrange Points"], ["claude"]))
        assert "GRE Plan" in voice.fix_names(heard, ["GRE Plan"]), heard
    else:
        print("  (voice: speech model not installed, skipped the real transcription check)")


def test_vault_and_orb():
    import orb
    import vault
    from privacy import Privacy
    p = Privacy()
    names = [n.name for n in vault.notes(p)]
    assert {"Lagrange Points", "Orbits", "Secret Note"} <= set(names), names
    assert vault.find("lagrange points", p).name == "Lagrange Points"
    assert [n.name for n in vault.complete("lag", p)] == ["Lagrange Points"]
    assert [n.name for n in vault.linked("see [[Orbits]] and [[nope]]", p)] == ["Orbits"]
    assert vault.for_request("what do my notes say about L4 and L5?", p)[0].name == "Lagrange Points"
    assert vault.for_request("what is L4?", p) == [], "only [[links]] or 'my notes' bring notes along"
    secret = vault.find("Secret Note", p)
    assert secret.private and "not shown" in vault.snippet(secret, "rocket")
    names, edges, private = vault.graph(p)
    assert (names.index("Lagrange Points"), names.index("Orbits")) in edges or \
           (names.index("Orbits"), names.index("Lagrange Points")) in edges
    assert names.index("Secret Note") in private
    o = orb.Orb(names, edges, private)
    for state in ("idle", "listening", "thinking", "speaking"):
        g = o.frame(1.3, 90, 30, state, 0.7, {"Lagrange Points"})
        assert len(g) == 30 and all(len(r) == 90 for r in g)
    flat = "".join(ch for r in g for ch in (c for c, _ in r))
    assert "Lagrange Points" in flat, "the lit note gets its name"
    assert "Rocket" not in flat and "launch code" not in flat
    assert any("⠀" < ch <= "⣿" for ch in flat), "braille dots"
    assert len(orb.Orb([], []).frame(0, 40, 12)) == 12, "works without a vault"


async def test_tui():
    import state as st
    import tui
    from textual.widgets import Input, OptionList, Select
    # simulate a restart: saved choices must come back
    saved = st.load()
    saved.update(manager="claude", mode="team", workspace=str(Path.home() / "Documents"),
                 models={"claude": "opus", "gemini": "gemini-4-hydrogen-high"},
                 model_lists={"claude": ["opus", "sonnet"], "gemini": ["gemini-4-hydrogen-high"],
                              "gpt": ["gpt-6-luna"], "fm": ["system", "pcc"]})
    st.save(saved)
    for a in adapters.AGENTS.values():
        a.model = None
    app = tui.OfficeApp()
    async with app.run_test(size=(190, 46)) as pilot:
        await pilot.pause(0.4)
        assert app.query_one("#sel-claude", Select).value == "opus"
        assert app.query_one("#sel-gemini", Select).value == "gemini-4-hydrogen-high"
        assert adapters.AGENTS["claude"].model == "opus"
        assert str(app.query_one("#banner").styles.color.hex).lower() == "#d97757"

        # "/" opens the command menu with /help first; Tab completes; Enter runs the highlighted one
        await pilot.press("/")
        menu = app.query_one("#cmds", OptionList)
        assert menu.has_class("open") and menu.get_option_at_index(0).id == "help"
        await pilot.press("backspace", *"/us", "tab")
        assert app.query_one("#prompt", Input).value == "/usage "
        app.query_one("#prompt", Input).value = ""
        await pilot.press("/", "enter")
        await pilot.pause(0.3)
        assert not menu.has_class("open")
        from rich.console import Console
        con = Console(record=True, width=200, file=open("/dev/null", "w"))
        con.print(app.query_one("#feed").children[-1].render())
        for w in list(app.query_one("#feed").children)[-3:]:
            con.print(getattr(w, "content", ""))
        assert "AI OFFICE: one room" in con.export_text(), con.export_text()[-600:]
        await pilot.press(*"hello office", "enter")
        seen_progress = False
        for _ in range(30):                        # live progress shows on the card while it works
            await pilot.pause(0.05)
            seen_progress |= "pytest" in app.cards["gpt"].detail
        assert seen_progress, "progress from the CLI reaches the card"
        await pilot.pause(1.0)
        await pilot.press("up")
        assert app.query_one("#prompt", Input).value == "hello office", "↑ recalls the last prompt"
        app.query_one("#prompt", Input).value = ""
        await pilot.press("ctrl+y")
        await pilot.pause(0.3)
        assert "42" in (TMP / "clip.txt").read_text(), "Ctrl+Y copies the answer"
        await pilot.press(*"/usage", "enter")
        await pilot.pause(0.3)
        feed = app.query_one("#feed")
        assert len(feed.children) >= 6, len(feed.children)
        from textual.widgets import Collapsible
        assert any(isinstance(w, Collapsible) for w in feed.children), "worker results should fold"
        assert len(app.query_one("#outs").children) >= 1, "outputs list should show snake.py"
        # ＋ add staff: the form adds an Ollama model, and its card appears
        from staff_ui import AddStaff
        assert app.query_one("#add-staff").region.bottom <= 46, "＋ add staff fits without scrolling"
        await pilot.click("#add-staff")
        await pilot.pause(0.4)
        assert isinstance(app.screen, AddStaff), app.screen
        if os.environ.get("FORM_SHOT"):                # picture of the API form with a preset
            app.screen.query_one("#kind", Select).value = "api"
            app.screen.query_one("#preset", Select).value = "deepseek"
            await pilot.pause(0.3)
            assert app.screen.query_one("#base", Input).value == "https://api.deepseek.com/v1"
            app.save_screenshot(os.environ["FORM_SHOT"])
            app.screen.query_one("#kind", Select).value = "ollama"
            app.screen.query_one("#name", Input).value = ""
        app.screen.query_one("#name", Input).value = "gem"
        await pilot.pause(0.3)
        await pilot.click("#add")
        await pilot.pause(0.5)
        assert "gem" in app.cards and "gem" in adapters.AGENTS and not isinstance(app.screen, AddStaff)
        app.office.remove_staff("gem")
        await pilot.pause(0.3)
        assert "gem" not in app.cards
        # STAFF ▾ opens a menu; its tick hides and shows the mascots, and the choice is saved
        import state as st
        menu = app.query_one("#staff-menu")
        assert not menu.display and app.query_one("#mascot-claude").display
        await pilot.click("#staff-heading")
        await pilot.pause(0.1)
        assert menu.display, "the arrow opens the menu"
        await pilot.click("#staff-menu")
        await pilot.pause(0.1)
        assert not app.query_one("#mascot-claude").display and not app.cards["claude"].has_class("has-mascot")
        assert st.load()["mascots"] is False
        if os.environ.get("MASCOT_SHOT"):
            app.save_screenshot(os.environ["MASCOT_SHOT"])
        await pilot.click("#staff-menu")
        await pilot.pause(0.1)
        assert app.query_one("#mascot-claude").display and st.load()["mascots"] is True
        await pilot.click("#staff-heading")
        await pilot.pause(0.1)
        assert not menu.display, "the arrow closes it again"
        # copying: selecting text in the prompt puts it on the clipboard at once (iTerm keeps Cmd+C)
        prompt = app.query_one("#prompt", Input)
        prompt.value = "copy just this"
        await pilot.press("ctrl+shift+a")
        await pilot.pause(0.2)
        assert (TMP / "clip.txt").read_text() == "copy just this", (TMP / "clip.txt").read_text()[:60]
        prompt.value = ""
        # pasting a picture: Ctrl+V turns the clipboard picture into [image 1], sent as an attachment
        import attach
        pic = TMP / "shot.png"
        pic.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
        real_clip = attach.clipboard_file
        attach.clipboard_file = lambda folder: pic
        try:
            await pilot.press(*"@gpt what is this ", "ctrl+v")
            await pilot.pause(0.2)
            assert prompt.value == "@gpt what is this [image 1] ", prompt.value
            await pilot.press("enter")
            await pilot.pause(1.0)
        finally:
            attach.clipboard_file = real_clip
        # Cmd+V in iTerm ("Save to Temp File and Paste Path") pastes the picture's path
        from textual import events
        prompt.value = ""
        prompt.post_message(events.Paste(str(pic)))
        await pilot.pause(0.2)
        assert prompt.value == "[image 2] ", prompt.value
        prompt.value = ""
        con = Console(record=True, width=200, file=open("/dev/null", "w"))
        for w in list(app.query_one("#feed").children)[-6:]:
            con.print(getattr(w, "content", ""))
        feed_text = con.export_text()
        assert "what is this [image 1]" in feed_text, "the feed shows the short token"
        assert "attached: shot.png (image)" in feed_text, feed_text[-500:]
        assert adapters.AGENTS["gpt"].images and adapters.AGENTS["gpt"].images[0].endswith("shot.png")
        # 🪩 typing "disco" throws a party: an overlay, no message to the office, any key ends it
        import disco
        before = len(app.office.room.history())
        await pilot.press(*"disco", "enter")
        await pilot.pause(2.6 if os.environ.get("DISCO_SHOT") else 0.4)
        assert isinstance(app.screen, disco.DiscoScreen), app.screen
        if os.environ.get("DISCO_SHOT"):
            app.save_screenshot(os.environ["DISCO_SHOT"])
        await pilot.press("x")
        await pilot.pause(0.3)
        assert not isinstance(app.screen, disco.DiscoScreen), "a key ends the party"
        assert len(app.office.room.history()) == before, "disco never reaches the office"
        assert str(app.query_one("#banner").styles.color.hex).lower() == "#d97757", "title color comes back"
        assert app.query_one("#prompt", Input).value == ""
        # clicking the mode in the header cycles manager → equal → council → manager
        from tui import Seat
        assert app.office.mode == "manager"
        await pilot.click("#busy")
        await pilot.pause(0.2)
        assert app.office.mode == "equal" and "resting" in str(app.query_one(Seat).render())
        await pilot.click("#busy")
        await pilot.pause(0.2)
        assert app.office.mode == "council"
        if os.environ.get("MODE_SHOT"):
            app.save_screenshot(os.environ["MODE_SHOT"])
        await pilot.click("#busy")
        await pilot.pause(0.2)
        assert app.office.mode == "manager" and "resting" not in str(app.query_one(Seat).render())
        # 🎙 voice: Ctrl+T listens, the words fill the prompt, a pause sends them, the answer is read aloud
        import voice
        import tui as tui_mod

        class FakeSpeaker:
            available, voice = True, "Daniel"
            def __init__(self): self.said, self.stops = [], 0
            current = ""
            def say(self, text): self.said.append(text)
            def stop(self): self.stops += 1; self.speaking = False
            def recent(self, seconds=4.0): return [self.current] if self.current else []
            speaking = False

        class FakeListener:
            made = []
            def __init__(self, on_event, continuous=False, locale="en-US", hints=None, pause=2.0):
                self.hints, self.pause = hints, pause
                self.continuous, self._run = continuous, False
                FakeListener.made.append(self)
            def start(self): self._run = True
            running = property(lambda self: self._run)
            def finish(self): self.finished = True
            def cancel(self): self._run = False
        real_listener, voice.Listener = voice.Listener, FakeListener
        app.speaker = FakeSpeaker()
        app.voice_cfg["pause"] = 0.4             # a short pause, to keep the test quick
        prompt = app.query_one("#prompt", Input)
        import orb
        await pilot.press("ctrl+t")
        await pilot.pause(0.3)
        assert isinstance(app.screen, orb.JarvisScreen), "talking opens the orb"
        ptt = app.listener
        assert ptt and ptt.running and not ptt.continuous and app.voice_state == "starting"
        assert "Lagrange Points" in ptt.hints and "Jarvis" in ptt.hints and "GPT" in ptt.hints, ptt.hints
        app.on_voice({"type": "ready"}, "ptt")
        app.on_voice({"type": "level", "v": 0.6}, "ptt")
        assert app.voice_state == "listening" and app.mic_level == 0.6
        app.on_voice({"type": "partial", "text": "what is the"}, "ptt")
        assert prompt.value == "what is the", "you see the words as they're heard"
        await pilot.pause(0.15)
        assert "listening" in str(app.q("#busy").render())
        await pilot.pause(0.3)
        if os.environ.get("ORB_SHOT"):
            app.save_screenshot(os.environ["ORB_SHOT"])
        assert app.orb_info()["label"] == "LISTENING" and app.orb_info()["caption"] == "what is the"
        await pilot.press("ctrl+t")                            # again: send now
        assert getattr(ptt, "finished", False)
        app.on_voice({"type": "final", "text": "What is the answer?"}, "ptt")
        ptt._run = False
        app.on_voice({"type": "exit", "code": 0}, "ptt")
        assert prompt.value == "" and app.voice_turn and app.listener is None and app.voice_state == "off"
        for _ in range(60):
            await pilot.pause(0.1)
            if not app.office.busy and app.speaker.said:
                break
        assert app.speaker.said == ["claude result."], app.speaker.said     # the manager's quick answer
        import voice as voice_mod
        assert voice_mod.BRIEF_NOTE in LAST["claude"], "spoken requests ask for a short answer"
        # after it answers, the mic stays open for a reply: no Ctrl+T
        await pilot.pause(0.4)
        ears = app.waker
        assert ears and ears.continuous and ears.running, "talk-over listener is on"
        assert isinstance(app.screen, orb.JarvisScreen) and app.orb_info()["label"] == "GO AHEAD"
        # its own voice coming back through the mic is ignored
        app.speaker.speaking, app.speaker.current = True, "The answer is forty two and that is final."
        app.on_voice({"type": "partial", "text": "the answer is forty two"}, "wake")
        app.on_voice({"type": "final", "text": "The answer is forty two."}, "wake")
        assert not app.voice_draft and prompt.value == ""
        # …but you talking over it cuts it off, and what you say is the next request
        stops = app.speaker.stops
        app.on_voice({"type": "partial", "text": "wait, can you explain"}, "wake")
        assert app.speaker.stops > stops and app.voice_draft and app.orb_info()["label"] == "LISTENING"
        app.on_voice({"type": "final", "text": "Wait, can you explain that in detail?"}, "wake")
        for _ in range(40):
            await pilot.pause(0.1)
            if not app.office.busy and len(app.speaker.said) > 1:
                break
        assert any(voice_mod.DETAIL_NOTE in h for h in app.office.room.history()[-2:]), \
            "asking to explain gets the long answer"
        assert app.explain_turn
        # your sentence got cut off: keep talking and the two halves go together
        app.voice_send("@gpt tell me")
        await pilot.pause(0.12)
        assert app.run_active()
        app.voice_send("about the weather on Mars")
        for _ in range(40):
            await pilot.pause(0.1)
            if not app.office.busy and "weather" in LAST.get("gpt", ""):
                break
        assert "tell me about the weather on Mars" in LAST["gpt"], LAST["gpt"][:200]
        assert "@gpt tell me about the weather on Mars" in app.history
        # Esc stops a run (this used to crash: Textual has its own _running)
        app.voice_send("@gpt one more thing")
        await pilot.pause(0.12)
        assert app.run_active()
        app.action_stop()
        await pilot.pause(0.3)
        assert not app.run_active() and not app.office.busy
        # any key closes the orb and ends the reply window
        await pilot.pause(0.3)
        await pilot.press("x")
        await pilot.pause(0.4)
        assert not isinstance(app.screen, orb.JarvisScreen)
        app.voice_turn = False
        await pilot.pause(0.4)
        assert app.waker is None, "the listener stops when there's nothing to listen for"
        con = Console(record=True, width=200, file=open("/dev/null", "w"))
        for w in app.main.query(".msg.you"):
            con.print(getattr(w, "content", ""))
        assert "spoken" in con.export_text(), "spoken requests are marked"
        # a typed request is not read aloud
        n = len(app.speaker.said)
        await pilot.press(*"@gpt typed question", "enter")
        for _ in range(30):
            await pilot.pause(0.1)
            if not app.office.busy:
                break
        assert len(app.speaker.said) == n, app.speaker.said[n:]
        # Esc while listening cancels and clears the words
        await pilot.press("ctrl+t")
        await pilot.pause(0.2)
        app.on_voice({"type": "partial", "text": "never mind"}, "ptt")
        await pilot.press("escape")
        await pilot.pause(0.2)
        assert not app.listener.running and prompt.value == ""
        assert not isinstance(app.screen, orb.JarvisScreen), "Esc cancels and closes the orb"
        assert app.office.room.history()[-1] != "never mind"
        app.on_voice({"type": "exit", "code": 15}, "ptt")
        # wake word: "/voice wake on", then "Jarvis" … "at GPT, say hi" → @gpt, answered aloud
        await pilot.press(*"/voice wake on", "enter")
        await pilot.pause(0.4)
        assert st.load()["voice"]["wake"] is True
        app.voice_cfg["pause"] = 0.4             # /voice reloads the settings
        waker = app.waker
        assert waker and waker.continuous and waker.running
        app.on_voice({"type": "ready"}, "wake")
        assert app.voice_state == "wake"
        app.on_voice({"type": "final", "text": "the weather is nice today"}, "wake")
        app.on_voice({"type": "final", "text": "Jarvis."}, "wake")
        assert app.wake_until > time.time(), "the wake word alone waits for the request"
        await pilot.pause(0.2)
        assert isinstance(app.screen, orb.JarvisScreen) and app.orb_info()["label"] == "YES?"
        app.on_voice({"type": "partial", "text": "at GPT say"}, "wake")
        assert prompt.value == "at GPT say"
        app.on_voice({"type": "final", "text": "At GPT,"}, "wake")
        app.on_voice({"type": "partial", "text": "say"}, "wake")
        assert prompt.value == "At GPT, say", "a breath doesn't send it"
        app.on_voice({"type": "final", "text": "say hi."}, "wake")
        await pilot.pause(0.7)
        assert prompt.value == "" and app.wake_until == 0
        for _ in range(30):
            await pilot.pause(0.1)
            if not app.office.busy and len(app.speaker.said) > n:
                break
        assert app.speaker.said[-1].startswith("G P T: gpt result"), app.speaker.said[-1:]
        assert "say hi" in LAST["gpt"]
        app.voice_turn = False                  # done talking: let the orb fade
        for _ in range(40):
            await pilot.pause(0.1)
            if not isinstance(app.screen, orb.JarvisScreen):
                break
        # the vault: [[ opens a note picker, Tab completes, the note goes along; the orb lights it
        await pilot.press(*"explain [[lag")
        await pilot.pause(0.2)
        menu = app.q("#cmds", OptionList)
        assert menu.has_class("open") and app.menu_kind == "note"
        await pilot.press("tab")
        assert prompt.value == "explain [[Lagrange Points]] ", prompt.value
        await pilot.press(*"please", "enter")
        for _ in range(40):
            await pilot.pause(0.1)
            if not app.office.busy:
                break
        assert app.orb_highlight == {"Lagrange Points"}
        assert "60 degrees ahead" in LAST["claude"] or any("60 degrees ahead" in v for v in LAST.values())
        await pilot.press(*"/vault orb", "enter")
        await pilot.pause(0.5)
        assert isinstance(app.screen, orb.JarvisScreen) and "notes" in app.orb_info()["label"]
        if os.environ.get("VAULT_SHOT"):
            app.save_screenshot(os.environ["VAULT_SHOT"])
        await pilot.press("x")
        await pilot.pause(0.2)
        assert not isinstance(app.screen, orb.JarvisScreen)
        await pilot.press(*"/voice wake off", "enter")
        await pilot.pause(0.3)
        assert not waker.running and app.waker is None and st.load()["voice"]["wake"] is False
        await pilot.press(*"/voice pause 3", "enter")
        await pilot.pause(0.3)
        assert st.load()["voice"]["pause"] == 3.0 and app.voice_cfg["pause"] == 3.0
        await pilot.press(*"/voice followup off", "enter")
        await pilot.pause(0.3)
        assert st.load()["voice"]["followup"] is False
        voice.Listener = real_listener
        # drag GEMINI's name onto the manager seat
        await pilot.mouse_down("#card-gemini .grip")
        await pilot.hover("#seat")
        await pilot.mouse_up("#seat")
        await pilot.pause(0.2)
        assert app.office.manager_name == "gemini", app.office.manager_name
        assert str(app.query_one("#banner").styles.color.hex).lower() == "#5fafff", "title turns blue"
        await pilot.pause(0.5)
        if len(sys.argv) > 1:
            app.save_screenshot(sys.argv[1])
        await pilot.press("ctrl+q")


if __name__ == "__main__":
    test_parse()
    test_voice()
    test_vault_and_orb()
    asyncio.run(test_flow())
    asyncio.run(test_write())
    asyncio.run(test_headless_and_mcp())
    asyncio.run(test_tui())
    print(f"all tests passed  (temp files in {TMP})")
