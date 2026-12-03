"""Full-screen dashboard for AI Office (Textual). Launch with `office`.

Left:   the manager seat (drag any staff card onto it) and the staff, each with a model picker.
Middle: the feed. Only the manager writes to you; worker results are folded.
Right:  environment, context, connectors, outputs.
"""
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

from rich.console import Group
from rich.markdown import Markdown
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import (Collapsible, Footer, Input, Label, ListItem, ListView, OptionList, Select,
                             Static)
from textual.widgets.option_list import Option

import config
from adapters import AGENTS
from commands import REGISTRY, dispatch, is_long
from office import Office, load_minutes

BANNER = (" ▄▀█ █   █▀█ █▀▀ █▀▀ █ █▀▀ █▀▀\n"
          " █▀█ █   █▄█ █▀  █▀  █ █▄▄ ██▄")
SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
HUE = {"manager": "#d97757", "claude": "#e8a47c", "gemini": "#5fafff", "gpt": "#87d787",
       "fm": "#2ec4b6", "you": "#ffffff", "system": "#8a8a8a"}
# The AI OFFICE title takes the manager's color.
TITLE_HUE = {"claude": "#d97757", "gemini": "#5fafff", "gpt": "#ffffff", "fm": "#2ec4b6"}
ROLE = {"claude": "reasoning · critique", "gemini": "long context · research",
        "gpt": "code · math · 2nd opinion", "fm": "on-device · private notes"}


def bar(frac: float, width: int = 16) -> str:
    n = max(0, min(width, round(frac * width)))
    return "█" * n + "░" * (width - n)


class Grip(Static):
    """The draggable part of a staff card (its name)."""
    ALLOW_SELECT = False
    def __init__(self, name: str):
        super().__init__(classes="grip")
        self.agent = name

    def render(self) -> Text:
        a = AGENTS[self.agent]
        t = Text()
        t.append("⠿ ", style="#4a4a4a")
        t.append(self.agent.upper(), style=f"bold {HUE[self.agent]}")
        t.append(f" {a.tier}", style="#5a5a5a")
        if self.app.office.manager_name == self.agent:
            t.append(" ★", style="#d97757")
        return t

    def on_mouse_down(self, event):
        if AGENTS[self.agent].available:
            self.capture_mouse()
            self.app.drag_start(self.agent)

    def on_mouse_move(self, event):
        if self.app.dragging:
            self.app.drag_hover(event.screen_x, event.screen_y)

    def on_mouse_up(self, event):
        self.release_mouse()
        self.app.drag_end(event.screen_x, event.screen_y)


class AgentCard(Vertical):
    ALLOW_SELECT = False

    def __init__(self, name: str):
        super().__init__(id=f"card-{name}", classes="card")
        self.agent = name
        self.state = "idle" if AGENTS[name].available else "offline"
        self.detail, self.frame = "", 0

    def compose(self) -> ComposeResult:
        a = AGENTS[self.agent]
        with Horizontal(classes="row"):
            yield Select([(a.model or "default", a.model or "")], value=a.model or "",
                         allow_blank=False, compact=True, id=f"sel-{self.agent}", classes="model",
                         disabled=not a.available)
            yield Grip(self.agent)
        line = Static(id=f"line-{self.agent}", classes="line")
        line.ALLOW_SELECT = False
        yield line

    def on_mount(self):
        if not AGENTS[self.agent].available:
            self.add_class("offline")
        self.update_line()

    def update_line(self):
        icon = {"idle": ("●", "#5a5a5a"), "working": (SPIN[self.frame % len(SPIN)], HUE[self.agent]),
                "done": ("✓", "#87d787"), "error": ("✗", "#ff5f5f"),
                "offline": ("○", "#444444")}[self.state]
        text = {"offline": "not installed", "idle": ROLE[self.agent]}.get(self.state, self.detail or self.state)
        text = " ".join(text.split())
        t = Text.assemble((f"{icon[0]} ", f"bold {icon[1]}"),
                          (text[:32] + "…" if len(text) > 32 else text,
                           "#ff8787" if self.state == "error" else "#9a9a9a"))
        self.query_one(f"#line-{self.agent}", Static).update(t)
        self.query_one(Grip).refresh()


class Seat(Static):
    """The manager seat. Drop a staff card here."""
    ALLOW_SELECT = False
    def render(self) -> Text:
        app = self.app
        name = app.office.manager_name
        a = AGENTS[name]
        working = app.manager_state == "working"
        t = Text()
        t.append("MANAGER SEAT\n", style="bold #6c6c6c")
        t.append(SPIN[app.frame % len(SPIN)] + " " if working else "★ ", style=TITLE_HUE.get(name, "#d97757"))
        t.append(name.upper(), style=f"bold {HUE[name]}")
        t.append(f"  {a.model or 'default'}\n", style="#9a9a9a")
        hint = app.manager_detail if working else (
            f"drop to make {app.dragging} manager" if app.dragging else "drag a staff name here to swap")
        t.append(f"  {hint[:32]}", style="#d97757" if app.dragging else "#5a5a5a")
        return t


class PromptInput(Input):
    """The prompt box. Up/Down/Tab drive the slash-command menu while it's open."""
    async def _on_key(self, event):
        moves = {"up": -1, "down": 1}
        if event.key in moves and self.app.menu_move(moves[event.key]):
            event.prevent_default(); event.stop(); return
        if event.key == "tab" and self.app.menu_complete():
            event.prevent_default(); event.stop(); return
        await super()._on_key(event)


class Sink:
    def __init__(self, app: "OfficeApp"):
        self.app = app

    def show(self, speaker, text, kind=""):
        self.app.add_msg(speaker, text, kind)

    def status(self, text):
        self.app.busy_text = text

    def agent(self, name, state, detail=""):
        self.app.set_agent(name, state, detail)

    def output(self, path, agent, lines):
        self.app.add_output(path, agent, lines)

    def clear(self):
        self.app.action_clear()

    def refresh(self):
        self.app.refresh_staff()


def make_msg(speaker: str, text: str, kind: str):
    hue = HUE.get(speaker, "#8a8a8a")
    plain = kind.startswith(("plan", "/")) or kind == "error" or speaker in ("you", "system")
    body = Text(text, style="#ff8787" if kind == "error" else "") if plain else Markdown(text)
    if kind.startswith("round") and speaker in AGENTS:       # worker result: folded away
        lines = str(text).count("\n") + 1
        box = Collapsible(Static(body), title=f"{speaker} · {kind} · {lines} lines",
                          collapsed=True, classes=f"msg fold {speaker}")
        box.styles.border_left = ("thick", hue)
        return box
    head = Text.assemble((speaker.upper(), f"bold {hue}"), (f"  {kind}" if kind else "", "#6c6c6c"),
                         (f"  {datetime.now():%H:%M}", "#4a4a4a"))
    w = Static(Group(head, body), classes=f"msg {speaker}")
    w.styles.border_left = ("thick", hue)
    return w


class OfficeApp(App):
    TITLE = "AI Office"
    CSS = """
    Screen { background: #121212; }
    #top { height: 4; padding: 0 1; background: #1a1a1a; border-bottom: solid #2a2a2a; }
    #banner { width: 34; color: #d97757; text-style: bold; padding-top: 1; }
    #info { width: 1fr; content-align: right middle; color: #8a8a8a; padding-top: 1; }
    #side { width: 42; padding: 1 1; border-right: solid #2a2a2a; }
    #seat { height: 5; padding: 0 1; margin-bottom: 1; background: #1c1714; border: round #3a2a22; }
    #seat.hot { border: round #d97757; background: #2a1d16; }
    .heading { color: #6c6c6c; text-style: bold; margin: 0 0 1 0; }
    .card { height: 4; margin-bottom: 1; padding: 0 1; background: #1a1a1a; }
    .card.offline { opacity: 50%; }
    .card.dragging { background: #2a1d16; }
    .card .row { height: 1; }
    .card .model { width: 18; margin-right: 1; }
    .card .grip { width: 1fr; }
    .card .line { height: 1; margin-top: 1; }
    #feed { padding: 0 1; }
    .msg { margin: 1 0 0 0; padding: 0 1; background: #171717; height: auto;
           border-top: none; border-right: none; border-bottom: none; }
    .msg.you { background: #1f1f1f; }
    .fold { padding: 0; }
    #busy { height: 1; padding: 0 2; color: #8a8a8a; }
    #prompt { margin: 0 1; border: tall #3a3a3a; background: #161616; }
    #cmds { display: none; max-height: 14; margin: 0 1; background: #1a1a1a; border: round #3a3a3a; }
    #cmds.open { display: block; }
    #prompt:focus { border: tall #d97757; }
    #panel { width: 36; padding: 1 1; border-left: solid #2a2a2a; }
    #panel Static { margin-bottom: 1; }
    #outs { height: 1fr; background: #121212; }
    #outs ListItem { padding: 0 1; }
    """
    BINDINGS = [
        Binding("escape", "stop", "Stop run"),
        Binding("ctrl+e", "end", "Save minutes & quit", priority=True),
        Binding("ctrl+b", "panel", "Side panel"),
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
        self.dragging: str | None = None
        self.manager_state, self.manager_detail = "idle", ""
        self.loading_models = True

    def compose(self) -> ComposeResult:
        with Horizontal(id="top"):
            yield Static(BANNER, id="banner")
            yield Static(id="info")
        with Horizontal():
            with Vertical(id="side"):
                yield Seat(id="seat")
                yield Static("STAFF", classes="heading")
                for name in AGENTS:
                    card = AgentCard(name)
                    self.cards[name] = card
                    yield card
            with Vertical():
                yield VerticalScroll(id="feed")
                yield OptionList(id="cmds")
                yield Static(id="busy")
                yield PromptInput(placeholder="Ask the office…   /help for commands · @gemini @gpt @claude @fm "
                                        "to ask one directly", id="prompt")
            with Vertical(id="panel"):
                yield Static(id="env")
                yield Static(id="ctx")
                yield Static(id="conn")
                yield Label("OUTPUTS", classes="heading")
                yield ListView(id="outs")
        yield Footer()

    def on_mount(self):
        self.set_interval(0.1, self.tick)
        self.query_one("#prompt").focus()
        n = len(load_minutes().split("\n### ")) if load_minutes() else 0
        online = ", ".join(self.office.roster) or "nobody"
        self.add_msg("system", f"Office open. Manager: {self.office.manager_name}. Staff online: {online}.\n"
                               f"Memory: {n} earlier minutes loaded. Privacy guard on: "
                               f"{len(self.office.privacy.files())} private notes stay with fm.\n"
                               "Only the manager writes to you: worker results are folded (click to "
                               "open) and code lands in Outputs. /help lists commands.", "")
        for r in reversed(self.office.room.outputs()):
            self.add_output(r["path"], r["agent"], r["lines"])
        self.load_models()
        self.update_panel()
        self.paint_title()
        self.tick()

    def paint_title(self):
        hue = TITLE_HUE.get(self.office.manager_name, "#d97757")
        self.query_one("#banner").styles.color = hue
        self.query_one(Seat).styles.border = ("round", hue)

    def on_resize(self, event):
        self.query_one("#panel").display = event.size.width >= 150

    @work
    async def load_models(self):
        for name in self.cards:
            if AGENTS[name].available:
                await self.office.model_options(name)
                self.set_select_options(name)
        self.loading_models = False

    def set_select_options(self, name: str):
        sel = self.query_one(f"#sel-{name}", Select)
        bad = set(self.office.state["unavailable"].get(name, []))
        current = AGENTS[name].model or ""
        opts = [("default", "")] + [
            (Text(f"{m} ✗", style="#5a5a5a strike") if m in bad else m, m)
            for m in self.office.state["model_lists"].get(name, [])]
        if current and current not in [v for _, v in opts]:
            opts.append((current, current))
        with sel.prevent(Select.Changed):
            sel.set_options(opts)
            sel.value = current

    # ---- live bits ----
    def tick(self):
        self.frame += 1
        for c in self.cards.values():
            if c.state == "working":
                c.frame = self.frame
                c.update_line()
        if self.manager_state == "working" or self.dragging:
            self.query_one(Seat).refresh()
        el = int(time.time() - self.started)
        self.query_one("#info", Static).update(Text.assemble(
            (datetime.now().strftime("%a %d %b  %H:%M:%S"), "#b0b0b0"), "\n",
            (f"session #{self.office.room.session_id} · open {el // 60}m{el % 60:02d}s", "#6c6c6c")))
        if self.frame % 10 == 1:
            self.update_panel()
        busy = self.query_one("#busy", Static)
        busy.update(Text.assemble((SPIN[self.frame % len(SPIN)] + " ", "#d97757"), self.busy_text,
                                  ("   esc to stop", "#5a5a5a")) if self.busy_text else "")

    def update_panel(self):
        o = self.office
        home = str(config.WORKSPACE).replace(str(Path.home()), "~")
        p = o.privacy
        self.query_one("#env", Static).update(Text.assemble(
            ("ENVIRONMENT\n", "bold #6c6c6c"),
            ("  ▭ workspace  ", "#6c6c6c"), (f"{home}\n", ""),
            ("  ▤ vault      ", "#6c6c6c"), (f"{config.VAULT_DIR.parent.name}/{config.VAULT_DIR.name}\n", ""),
            ("  ★ manager    ", "#6c6c6c"), (f"{o.manager_name} · {AGENTS[o.manager_name].model or 'default'}\n", ""),
            ("  ◉ privacy    ", "#6c6c6c"),
            (f"{'on' if p.enabled else 'OFF'} · {len(p.files())} private"
             + (f" · {p.blocked} blocked" if p.blocked else ""),
             "#87d787" if p.enabled else "#ff8787")))
        row = o.room.db.execute("SELECT in_tokens FROM calls WHERE session_id=? AND agent='manager' "
                                "AND ok=1 AND in_tokens IS NOT NULL ORDER BY id DESC LIMIT 1",
                                (o.room.session_id,)).fetchone()
        used = row[0] if row else 0
        window = config.CONTEXT_WINDOWS.get(o.manager_name, 200_000)
        frac = used / window if window else 0
        use = o.room.usage(this_session=True)
        calls = sum(r["calls"] for r in use)
        tokens = sum((r["tin"] or 0) + (r["tout"] or 0) for r in use)
        self.query_one("#ctx", Static).update(Text.assemble(
            ("CONTEXT", "bold #6c6c6c"), (f"  {frac:.0%}\n", "#b0b0b0"),
            (f"  {bar(frac)}\n", "#7c6cf0" if frac < 0.8 else "#ff8787"),
            (f"  ≈{used / 1000:.1f}k of {window // 1000}k (manager)\n", "#6c6c6c"),
            (f"  {o.prompts} requests · {calls} calls · {tokens / 1000:.1f}k tok\n", "#6c6c6c"),
            (f"  round cap {o.max_rounds}", "#6c6c6c")))
        errs = {r["agent"] for r in o.room.db.execute(
            "SELECT agent FROM calls WHERE session_id=? AND id IN (SELECT MAX(id) FROM calls "
            "WHERE session_id=? GROUP BY agent) AND ok=0", (o.room.session_id, o.room.session_id))}
        online = [n for n in AGENTS if n in o.roster]
        t = Text.assemble(("CONNECTORS", "bold #6c6c6c"),
                          (f"  {len(online)} on · {len(AGENTS) - len(online)} off\n", "#b0b0b0"))
        for n, a in AGENTS.items():
            dot, col = ("✗", "#ff5f5f") if n in errs else ("●", "#87d787") if n in o.roster else ("○", "#444444")
            t.append(f"  {dot} ", style=col)
            t.append(f"{n:<7}", style=HUE[n])
            t.append(f"{a.tier:<6}{a.binary.rsplit('/', 1)[-1]}\n", style="#6c6c6c")
        self.query_one("#conn", Static).update(t)

    def add_msg(self, speaker, text, kind=""):
        feed = self.query_one("#feed", VerticalScroll)
        feed.mount(make_msg(speaker, text, kind))
        feed.scroll_end(animate=False)

    def add_output(self, path, agent, lines):
        item = ListItem(Label(Text.assemble((str(path).rsplit('/', 1)[-1], HUE.get(agent, "")),
                                            (f"  {lines} lines", "#5a5a5a"))))
        item.path = str(path)
        self.query_one("#outs", ListView).insert(0, [item])

    @on(ListView.Selected, "#outs")
    def open_output(self, event: ListView.Selected):
        path = getattr(event.item, "path", None)
        if path:
            cmd = ["code", path] if shutil.which("code") else ["open", path]
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def set_agent(self, name, state, detail=""):
        if name == "manager":
            self.manager_state, self.manager_detail = state, detail
            self.query_one(Seat).refresh()
        elif name in self.cards:
            card = self.cards[name]
            card.state, card.detail = state, detail
            card.update_line()

    def refresh_staff(self):
        self.query_one(Seat).refresh()
        for name, card in self.cards.items():
            card.update_line()
            if not self.loading_models and AGENTS[name].available:
                self.set_select_options(name)
        self.update_panel()
        self.paint_title()

    # ---- drag a staff name onto the seat ----
    def drag_start(self, name):
        self.dragging = name
        self.cards[name].add_class("dragging")
        self.query_one(Seat).refresh()

    def _over_seat(self, x, y) -> bool:
        try:
            w, _ = self.screen.get_widget_at(x, y)
        except Exception:
            return False
        while w is not None:
            if isinstance(w, Seat):
                return True
            w = w.parent
        return False

    def drag_hover(self, x, y):
        self.query_one(Seat).set_class(self._over_seat(x, y), "hot")

    def drag_end(self, x, y):
        name, self.dragging = self.dragging, None
        seat = self.query_one(Seat)
        seat.remove_class("hot")
        if name:
            self.cards[name].remove_class("dragging")
            if self._over_seat(x, y) and name != self.office.manager_name:
                err = self.office.set_manager(name)
                self.add_msg("system", err or f"{name} is now the manager.", "error" if err else "")
        seat.refresh()

    @on(Select.Changed)
    def model_changed(self, event: Select.Changed):
        name = event.select.id.removeprefix("sel-")
        value = event.value or None
        if value and value in self.office.state["unavailable"].get(name, []):
            self.add_msg("system", f"{value} didn't work for {name}. /models check retests.", "error")
            self.set_select_options(name)
            return
        if value != AGENTS[name].model:
            self.office.set_model(name, value)
            self.add_msg("system", f"{name} now uses {value or 'its default model'}.", "")

    # ---- input: every line goes through commands.dispatch ----
    @on(Input.Submitted, "#prompt")
    def submitted(self, event: Input.Submitted):
        line = event.value.strip()
        menu = self.query_one("#cmds", OptionList)
        if menu.has_class("open") and menu.highlighted is not None:
            line = "/" + menu.get_option_at_index(menu.highlighted).id
        self.close_menu()
        event.input.value = ""
        if line:
            self.send(line)

    # ---- slash-command menu: opens while you type the command word ----
    @on(Input.Changed, "#prompt")
    def typed(self, event: Input.Changed):
        v = event.value
        menu = self.query_one("#cmds", OptionList)
        if not v.startswith("/") or " " in v:
            return self.close_menu()
        word = v[1:].lower()
        names = [n for n in REGISTRY if n.startswith(word)] or \
                [n for n in REGISTRY if word in n]
        if not names:
            return self.close_menu()
        menu.clear_options()
        menu.add_options([Option(Text.assemble((REGISTRY[n].usage, "bold #e0e0e0"), "  ",
                                               (REGISTRY[n].summary, "#7a7a7a")), id=n) for n in names])
        menu.highlighted = 0
        menu.add_class("open")

    def close_menu(self):
        self.query_one("#cmds", OptionList).remove_class("open")

    def menu_move(self, step: int) -> bool:
        menu = self.query_one("#cmds", OptionList)
        if not menu.has_class("open") or not menu.option_count:
            return False
        menu.highlighted = ((menu.highlighted or 0) + step) % menu.option_count
        return True

    def menu_complete(self) -> bool:
        menu = self.query_one("#cmds", OptionList)
        if not menu.has_class("open") or menu.highlighted is None:
            return False
        prompt = self.query_one("#prompt", Input)
        prompt.value = "/" + menu.get_option_at_index(menu.highlighted).id + " "
        prompt.cursor_position = len(prompt.value)
        return True

    @on(OptionList.OptionSelected, "#cmds")
    def picked(self, event: OptionList.OptionSelected):
        self.close_menu()
        prompt = self.query_one("#prompt", Input)
        prompt.value = ""
        prompt.focus()
        self.send("/" + event.option.id)

    def send(self, line: str):
        self.add_msg("you", line, "")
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
                        c.update_line()
                if self.manager_state == "working":
                    self.set_agent("manager", "idle")

    # ---- actions ----
    def _running(self) -> bool:
        return any(w.group == "office" and w.is_running for w in self.workers)

    def action_stop(self):
        if self.query_one("#cmds").has_class("open"):
            return self.close_menu()
        if self._running():
            self.workers.cancel_group(self, "office")
            self.office.room.post("system", "note", "stopped by the user")
            self.add_msg("system", "Stopped.", "")

    def action_clear(self):
        self.query_one("#feed", VerticalScroll).remove_children()

    def action_panel(self):
        panel = self.query_one("#panel")
        panel.display = not panel.display

    def action_end(self):
        if self._running():
            self.action_stop()
            self.set_timer(0.3, lambda: self.send("/end"))
        else:
            self.send("/end")

    def action_quit_now(self):
        self.office.room.end(self.office.manager.session_id, None)
        self.exit()


if __name__ == "__main__":
    OfficeApp().run()
