"""Offline tests: fake agents, temp database and vault. No CLI is called.

    .venv/bin/python tests/test_office.py
"""
import asyncio
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import config  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="ai-office-test-"))
config.DB_PATH = TMP / "test.db"
config.VAULT_DIR = TMP / "vault" / "AI Office"
config.STATE_PATH = TMP / "state.json"
config.OUTPUTS_DIR = TMP / "outputs"
PRIVATE = TMP / "vault" / "Secret Note.md"
PRIVATE.parent.mkdir(parents=True)
PRIVATE.write_text("---\ntype: note\n---\nThe test rocket launch code is alpha bravo charlie delta echo foxtrot.\n")
TAGGED = TMP / "vault" / "Tagged.md"
TAGGED.write_text("---\ntags: [money, private]\n---\nThis tagged note holds a very private sentence about savings.\n")
config.PRIVATE_PATHS = [str(PRIVATE)]
config.PRIVATE_SCAN_DIRS = [str(TMP / "vault")]
SNAKE = "`snake.py`\n```python\n" + "\n".join(f"line_{i} = {i}" for i in range(30)) + "\n```"

import adapters  # noqa: E402
from adapters import Result  # noqa: E402
from commands import dispatch, is_long, parse  # noqa: E402
from office import Office  # noqa: E402

# ---------- fakes ----------
STEP = {"n": 0}


async def fake_manager(self, text, context="", timeout=0, raw=False):
    await asyncio.sleep(0.01)
    self.session_id = "fake-session"
    if "Write the meeting minutes" in text:
        return Result.of("## Summary\nTest session.\n## Next steps\n- none", 500, 40, 0.01)
    STEP["n"] += 1
    if STEP["n"] % 2 == 1:
        return Result.of(json.dumps({"done": False, "note": "Split it.", "tasks": {
            "gemini": "Summarize the reading.", "gpt": "Check the arithmetic."}}), 900, 60, 0.02)
    return Result.of(json.dumps({"done": True, "final": "**Answer:** 42\n\n" + SNAKE}), 1200, 30, 0.02)


async def fake_worker(self, prompt, context="", timeout=0, raw=False):
    if raw:                                    # sitting in the manager seat
        return await fake_manager(self, prompt, raw=True)
    await asyncio.sleep(0.05 if self.name != "gpt" else 0.3)
    return Result.of(f"{self.name} result\n\n" + (SNAKE if self.name == "gpt" else ""), 2000, 100)


adapters.ClaudeAgent.ask = fake_manager
adapters.GeminiAgent.ask = fake_worker
adapters.CodexAgent.ask = fake_worker
adapters.AppleFMAgent.ask = fake_worker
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
    assert is_long("hello") and is_long("/ping") and not is_long("/usage")


async def test_flow():
    cap = Capture()
    o = Office(cap)
    run = lambda line: dispatch(o, line)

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

    assert await run("/end") == "quit"
    assert list(config.VAULT_DIR.glob("*AI Office minutes.md"))
    assert await dispatch(Office(Capture()), "quit") == "quit"


async def test_tui():
    import state as st
    import tui
    from textual.widgets import Input, OptionList, Select
    # simulate a restart: saved choices must come back
    saved = st.load()
    saved.update(manager="claude", models={"claude": "opus", "gemini": "gemini-4-hydrogen-high"},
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
        await pilot.pause(1.5)
        await pilot.press(*"/usage", "enter")
        await pilot.pause(0.3)
        feed = app.query_one("#feed")
        assert len(feed.children) >= 6, len(feed.children)
        from textual.widgets import Collapsible
        assert any(isinstance(w, Collapsible) for w in feed.children), "worker results should fold"
        assert len(app.query_one("#outs").children) >= 1, "outputs list should show snake.py"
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
    asyncio.run(test_flow())
    asyncio.run(test_tui())
    print(f"all tests passed  (temp files in {TMP})")
