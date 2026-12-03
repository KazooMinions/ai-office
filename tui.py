"""Full-screen dashboard for AI Office (Textual). Launch with `office`."""
import time
from datetime import datetime

from rich.console import Group
from rich.markdown import Markdown
from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Footer, Input, Static

import config
from adapters import AGENTS, AgentError
from commands import dispatch, is_long
from office import Office, load_minutes

BANNER = (" ▄▀█ █   █▀█ █▀▀ █▀▀ █ █▀▀ █▀▀\n"
          " █▀█ █   █▄█ █▀  █▀  █ █▄▄ ██▄")
SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
HUE = {"manager": "#d97757", "claude": "#e8a47c", "gemini": "#5fafff", "gpt": "#87d787",
       "you": "#ffffff", "system": "#8a8a8a"}
STAFF = [("manager", "claude", "senior manager"),
         ("claude", "claude", "reasoning · critique"),
         ("gemini", "agy", "long context · research"),
         ("gpt", "codex", "code · math · 2nd opinion")]


class AgentCard(Static):
    def __init__(self, name: str, cli: str, role: str, online: bool):
        super().__init__(id=f"agent-{name}", classes="card")
        self.agent, self.cli, self.role = name, cli, role
        self.state = "idle" if online else "offline"
        self.detail, self.frame = "", 0

    def render(self) -> Text:
        icon = {"idle": ("●", "#5a5a5a"), "working": (SPIN[self.frame % len(SPIN)], HUE[self.agent]),
                "done": ("✓", "#87d787"), "error": ("✗", "#ff5f5f"),
                "offline": ("○", "#444444")}[self.state]
        t = Text()
        t.append(f"{icon[0]} ", style=f"bold {icon[1]}")
        t.append(self.agent.upper(), style=f"bold {HUE[self.agent]}")
        t.append(f"  {self.cli}\n", style="#6c6c6c")
        t.append(f"  {self.role}\n", style="#8a8a8a")
        line = {"offline": "not installed", "idle": "idle"}.get(self.state, self.detail or self.state)
        line = " ".join(line.split())
        t.append(f"  {line[:29] + '…' if len(line) > 29 else line}",
                 style="#ff8787" if self.state == "error" else "#b0b0b0")
        return t


class Msg(Static):
    def __init__(self, speaker: str, text: str, kind: str):
        hue = HUE.get(speaker, "#8a8a8a")
        head = Text.assemble((speaker.upper(), f"bold {hue}"),
                             (f"  {kind}" if kind else "", "#6c6c6c"),
                             (f"  {datetime.now():%H:%M}", "#4a4a4a"))
        plain = kind.startswith("plan") or kind == "error" or speaker in ("you", "system")
        body = Text(text, style="#ff8787" if kind == "error" else "") if plain else Markdown(text)
        super().__init__(Group(head, body), classes=f"msg {speaker}")
        self.styles.border_left = ("thick", hue)


class Sink:
    def __init__(self, app: "OfficeApp"):
        self.app = app

    def show(self, speaker, text, kind=""):
        self.app.add_msg(speaker, text, kind)

    def status(self, text):
        self.app.busy_text = text

    def clear(self):
        self.app.action_clear()

    def agent(self, name, state, detail=""):
        if name in self.app.cards:
            card = self.app.cards[name]
            card.state, card.detail = state, detail
            card.refresh()


class OfficeApp(App):
    TITLE = "AI Office"
    CSS = """
    Screen { background: #121212; }
    #top { height: 4; padding: 0 1; background: #1a1a1a; border-bottom: solid #2a2a2a; }
    #banner { width: 34; color: #d97757; text-style: bold; padding-top: 1; }
    #info { width: 1fr; content-align: right middle; color: #8a8a8a; padding-top: 1; }
    #side { width: 38; padding: 1 1; border-right: solid #2a2a2a; }
    .heading { color: #6c6c6c; text-style: bold; margin-bottom: 1; }
    .card { height: 4; margin-bottom: 1; padding: 0 1; background: #1a1a1a; }
    #stats { margin-top: 1; color: #8a8a8a; }
    #feed { padding: 0 1; }
    .msg { margin: 1 0 0 0; padding: 0 1; background: #171717; height: auto;
           border-top: none; border-right: none; border-bottom: none; border-title-style: bold; }
    .msg.you { background: #1f1f1f; }
    #busy { height: 1; padding: 0 2; color: #8a8a8a; }
    #prompt { margin: 0 1; border: tall #3a3a3a; background: #161616; }
    #prompt:focus { border: tall #d97757; }
    """
    BINDINGS = [
        Binding("escape", "stop", "Stop run"),
        Binding("ctrl+e", "end", "Save minutes & quit", priority=True),
        Binding("ctrl+l", "clear", "Clear feed"),
        Binding("ctrl+q", "quit_now", "Quit", priority=True),
    ]

    def __init__(self):
        super().__init__()
        self.office = Office(Sink(self))
        self.cards: dict[str, AgentCard] = {}
        self.busy_text = ""
        self.started = time.time()
        self.frame = 0

    def compose(self) -> ComposeResult:
        with Horizontal(id="top"):
            yield Static(BANNER, id="banner")
            yield Static(id="info")
        with Horizontal():
            with Vertical(id="side"):
                yield Static("STAFF", classes="heading")
                for name, cli, role in STAFF:
                    online = AGENTS["claude"].available if name == "manager" else name in self.office.roster
                    card = AgentCard(name, cli, role, online)
                    self.cards[name] = card
                    yield card
                yield Static(id="stats")
            with Vertical():
                yield VerticalScroll(id="feed")
                yield Static(id="busy")
                yield Input(placeholder="Ask the office…   /help for commands · @gemini @gpt @claude to ask one directly",
                            id="prompt")
        yield Footer()

    def on_mount(self):
        self.set_interval(0.1, self.tick)
        self.query_one("#prompt").focus()
        n = len(load_minutes().split("\n### ")) if load_minutes() else 0
        online = ", ".join(self.office.roster) or "nobody"
        self.add_msg("system", f"Office open. Workers online: {online}.\n"
                               f"Memory: {n} earlier minutes loaded from the vault.\n"
                               f"Rounds per request: {self.office.max_rounds}. Workspace: {config.WORKSPACE}\n"
                               f"/help lists commands. /usage shows what each agent has cost.", "")
        self.tick()

    # ---- live bits ----
    def tick(self):
        self.frame += 1
        for c in self.cards.values():
            if c.state == "working":
                c.frame = self.frame
                c.refresh()
        el = int(time.time() - self.started)
        self.query_one("#info", Static).update(Text.assemble(
            (datetime.now().strftime("%a %d %b  %H:%M:%S"), "#b0b0b0"), "\n",
            (f"session #{self.office.room.session_id} · open {el // 60}m{el % 60:02d}s", "#6c6c6c")))
        if self.frame % 10 == 1:          # stats once a second, not every frame
            self.update_stats()
        busy = self.query_one("#busy", Static)
        if self.busy_text:
            busy.update(Text.assemble((SPIN[self.frame % len(SPIN)] + " ", "#d97757"),
                                      self.busy_text, ("   esc to stop", "#5a5a5a")))
        else:
            busy.update("")

    def update_stats(self):
        use = self.office.room.usage(this_session=True)
        calls = sum(r["calls"] for r in use)
        tokens = sum((r["tin"] or 0) + (r["tout"] or 0) for r in use)
        self.query_one("#stats", Static).update(Text.assemble(
            ("SESSION\n", "bold #6c6c6c"),
            (f"  requests   {self.office.prompts}\n", ""),
            (f"  calls      {calls}\n", ""),
            (f"  tokens     {tokens / 1000:.1f}k\n" if tokens >= 1000 else f"  tokens     {tokens}\n", ""),
            (f"  round cap  {self.office.max_rounds}\n", ""),
            ("\nVAULT →\n", "bold #6c6c6c"),
            (f"  {config.VAULT_DIR.parent.name}/{config.VAULT_DIR.name}", "#6c6c6c")))

    def add_msg(self, speaker, text, kind=""):
        feed = self.query_one("#feed", VerticalScroll)
        feed.mount(Msg(speaker, text, kind))
        feed.scroll_end(animate=False)

    # ---- input: every line goes through commands.dispatch ----
    @on(Input.Submitted, "#prompt")
    def submitted(self, event: Input.Submitted):
        line = event.value.strip()
        event.input.value = ""
        if line:
            self.send(line)

    def send(self, line: str):
        self.add_msg("you", line, "")
        # model-calling lines go in the "office" group so Esc can stop them
        self.run_worker(self.run_line(line), group="office" if is_long(line) else "cmd")

    async def run_line(self, line: str):
        try:
            if await dispatch(self.office, line) == "quit":
                self.busy_text = "closing"
                self.set_timer(1.2, self.exit)
                return
        finally:
            if not self.office.busy and self.busy_text != "closing":
                self.busy_text = ""
                for c in self.cards.values():
                    if c.state == "working":
                        c.state, c.detail = "idle", ""
                        c.refresh()

    # ---- actions ----
    def _running(self) -> bool:
        return any(w.group == "office" and w.is_running for w in self.workers)

    def action_stop(self):
        if self._running():
            self.workers.cancel_group(self, "office")
            self.office.room.post("system", "note", "stopped by the user")
            self.add_msg("system", "Stopped.", "")

    def action_clear(self):
        self.query_one("#feed", VerticalScroll).remove_children()

    def action_end(self):
        if self._running():                  # stop the run first, then minute it
            self.action_stop()
            self.set_timer(0.3, lambda: self.send("/end"))
        else:
            self.send("/end")

    def action_quit_now(self):
        self.office.room.end(self.office.manager.session_id, None)
        self.exit()


if __name__ == "__main__":
    OfficeApp().run()
