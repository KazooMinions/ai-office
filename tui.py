"""Full-screen dashboard for AI Office (Textual). Launch with `office`.

Left:   the manager seat (drag any staff card onto it) and the staff, each with a model picker.
Middle: the feed. Only the manager writes to you; worker results are folded.
Right:  environment, context, connectors, outputs.
"""
import os
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path

from rich.console import Group
from rich.markdown import Markdown
from rich.syntax import Syntax
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.css.query import NoMatches
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import (Collapsible, Footer, Input, Label, ListItem, ListView, OptionList, Select,
                             Static)
from textual.widgets.option_list import Option

import attach
import state as st
import config
import disco
import mascots
import orb as orb_mod
import vault
import voice
from adapters import AGENTS, LIMITS
from commands import NEEDS_MODEL, REGISTRY, dispatch, is_long, voice_settings
from office import Office, load_minutes

BANNER = (" ▄▀▄ ▀█▀   █▀█ █▀▀ █▀▀ ▀█▀ █▀▀ █▀▀\n"      # 5-pixel-tall letters, so E, F and C
          " █▀█  █    █ █ █▀  █▀   █  █   █▀\n"       # each keep their own shape
          " ▀ ▀ ▀▀▀   ▀▀▀ ▀   ▀   ▀▀▀ ▀▀▀ ▀▀▀")
SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
HUE = {"manager": "#d97757", "claude": "#e8a47c", "gemini": "#5fafff", "gpt": "#87d787",
       "fm": "#2ec4b6", "ollama": "#c3a6ff", "you": "#ffffff", "system": "#8a8a8a"}
# The AI OFFICE title takes the manager's color.
TITLE_HUE = {"claude": "#d97757", "gemini": "#5fafff", "gpt": "#ffffff", "fm": "#2ec4b6",
             "ollama": "#c3a6ff"}

def hue(name: str) -> str:
    """Dashboard color for an agent: built-ins from HUE, added staff carry their own."""
    return HUE.get(name) or (AGENTS[name].hue if name in AGENTS else "#b0b0b0")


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
        t.append(self.agent.upper(), style=f"bold {hue(self.agent)}")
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
        self.detail, self.frame, self.since = "", 0, 0.0
        self.mascot = mascots.which(name, AGENTS[name])

    def compose(self) -> ComposeResult:
        a = AGENTS[self.agent]
        if self.mascot:
            pic = Static(self.mascot_text(), id=f"mascot-{self.agent}", classes="mascot")
            pic.ALLOW_SELECT = False
            yield pic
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
        self.show_mascot(self.app.show_mascots)
        self.update_line()

    def show_mascot(self, on: bool):
        if self.mascot:
            self.set_class(on, "has-mascot")
            self.query_one(f"#mascot-{self.agent}").display = on

    def mascot_text(self) -> Text:
        return mascots.render(self.mascot, working=self.state == "working", frame=self.frame // 4,
                              dim=self.state == "offline")

    def update_line(self):
        icon = {"idle": ("●", "#5a5a5a"), "working": (SPIN[self.frame % len(SPIN)], hue(self.agent)),
                "done": ("✓", "#87d787"), "error": ("✗", "#ff5f5f"),
                "offline": ("○", "#444444")}[self.state]
        text = {"offline": "not installed"}.get(self.state, self.detail or self.state)
        text = " ".join(text.split())
        if self.state == "working":
            text = f"{time.time() - self.since:.0f}s · {text}"
        t = Text.assemble((f"{icon[0]} ", f"bold {icon[1]}"),
                          (text[:32] + "…" if len(text) > 32 else text,
                           "#ff8787" if self.state == "error" else "#9a9a9a"))
        self.query_one(f"#line-{self.agent}", Static).update(t)
        self.query_one(Grip).refresh()
        if self.mascot:
            self.query_one(f"#mascot-{self.agent}", Static).update(self.mascot_text())


class StaffHeading(Static):
    """STAFF ▾ : the arrow opens a small menu with the show-mascots tick."""
    ALLOW_SELECT = False

    def render(self) -> Text:
        open_ = self.screen.query_one("#staff-menu").display
        return Text.assemble(("STAFF ", "bold #6c6c6c"), ("▴" if open_ else "▾", "bold #8a8a8a"))

    def on_click(self):
        menu = self.screen.query_one("#staff-menu")
        menu.display = not menu.display
        self.refresh()
        self.screen.query_one("#prompt").focus()


class StaffMenu(Static):
    """The menu under STAFF ▾. Click the line to tick or untick it."""
    ALLOW_SELECT = False

    def render(self) -> Text:
        on = self.app.show_mascots
        return Text.assemble(("[", "#6c6c6c"), ("✓" if on else " ", "bold #87d787"), ("] ", "#6c6c6c"),
                             ("show mascots", "#b0b0b0"))

    def on_click(self):
        self.app.set_mascots(not self.app.show_mascots)
        self.refresh()
        self.screen.query_one("#prompt").focus()


class AddButton(Static):
    """＋ add staff: opens the form (staff_ui.AddStaff)."""
    ALLOW_SELECT = False

    def render(self) -> Text:
        return Text.assemble(("＋ ", "bold #d97757"), ("add staff", "#b0b0b0"),
                             ("   Ollama · API · any AI CLI", "#4a4a4a"))

    def on_click(self):
        self.app.open_add_staff()


MODE_HUE = {"manager": "#d97757", "equal": "#87d787", "council": "#c3a6ff"}


class StatusLine(Static):
    """The header's first line. While idle it shows the mode; click it to switch."""
    ALLOW_SELECT = False

    def on_click(self):
        app = self.app
        if app.busy_text or app.office.busy:
            return
        order = ["manager", "equal", "council"]
        nxt = order[(order.index(app.office.mode) + 1) % 3]
        app.office.set_mode(nxt)
        app.notify({"manager": "Manager mode: only the manager answers you.",
                    "equal": "Equal mode: every seat answers on its own.",
                    "council": "Council mode: opinions, a vote, then everyone works."}[nxt], timeout=3)
        self.screen.query_one(Seat).refresh()
        self.screen.query_one("#prompt").focus()


class Seat(Static):
    """The manager seat. Drop a staff card here."""
    ALLOW_SELECT = False
    def render(self) -> Text:
        app = self.app
        name = app.office.manager_name
        a = AGENTS[name]
        working = app.manager_state == "working"
        t = Text()
        if app.office.mode != "manager" and not app.dragging:
            t.append("MANAGER SEAT · resting\n", style="bold #6c6c6c")
            t.append("☆ ", style="#5a5a5a")
            t.append(name.upper(), style="bold #5a5a5a")
            t.append(f"  {a.model or 'default'}\n", style="#4a4a4a")
            t.append("  " + ("equal mode: nobody's in charge" if app.office.mode == "equal"
                             else "council mode: the seats vote"), style=MODE_HUE[app.office.mode])
            return t
        t.append("MANAGER SEAT\n", style="bold #6c6c6c")
        t.append(SPIN[app.frame % len(SPIN)] + " " if working else "★ ", style=TITLE_HUE.get(name, hue(name)))
        t.append(name.upper(), style=f"bold {hue(name)}")
        t.append(f"  {a.model or 'default'}\n", style="#9a9a9a")
        hint = app.manager_detail if working else (
            f"drop to make {app.dragging} manager" if app.dragging else "drag a staff name here to swap")
        t.append(f"  {hint[:32]}", style="#d97757" if app.dragging else "#5a5a5a")
        return t


class MicButton(Static):
    """The microphone, far left of the prompt: click it (or Ctrl+T) to talk. Grey at rest, red with
    a level meter while it listens, gold while "Jarvis" can hear you, blue while it reads aloud."""
    ALLOW_SELECT = False
    MIC = ["..ooo..",           # capsule
           "..ogo..",
           "s.ooo.s",           # holder
           ".sssss.",
           "...s...",           # stand
           "..sss.."]
    LEVELS = " ▁▂▃▄▅▆▇█"

    def render(self) -> Text:
        app = self.app
        lit, meter = "#8a8a8a", ""
        if app.voice_state == "listening":
            lit = "#ff5f5f" if app.frame % 8 < 5 else "#c04040"
            meter = "#ff8787"
        elif app.voice_state == "starting":
            lit = "#d97757"
        elif app.speaker.speaking:
            lit, meter = "#5fafff", "#5fafff"
        elif app.voice_state == "wake":
            lit = "#ffb030"
        mic = mascots.paint(self.MIC, {"o": lit, "g": "#2a2a2a", "s": "#6c6c6c"})
        out = Text(no_wrap=True)
        level = app.mic_level if app.voice_state == "listening" else (
            0.35 + 0.3 * ((app.frame // 2) % 3) / 2 if app.speaker.speaking else 0.0)
        for row, line in enumerate(mic.split("\n")):
            if row:
                out.append("\n")
            out.append(" ")
            out.append_text(line)
            if meter:                         # a vertical meter beside the mic, 3 rows tall
                fill = max(0.0, min(1.0, level * 3 - (2 - row)))
                out.append(" " + self.LEVELS[int(fill * 8)], style=meter)
        return out

    def on_click(self):
        self.app.action_voice()
        self.app.q("#prompt").focus()


class PromptInput(Input):
    """The prompt box. Up/Down/Tab drive the slash-command menu while it's open.

    Copying: iTerm keeps Cmd+C for itself and never tells the app, so text selected here is put
    on the clipboard as soon as it's selected; Cmd+C (or Ctrl+C) then has it. Pasting: Ctrl+V
    attaches a picture on the clipboard (a screenshot, a copied image or file), else pastes text.
    """
    async def _on_key(self, event):
        moves = {"up": -1, "down": 1}
        if event.key in moves and (self.app.menu_move(moves[event.key])
                                   or self.app.history_move(moves[event.key])):
            event.prevent_default(); event.stop(); return
        if event.key == "tab" and self.app.menu_complete():
            event.prevent_default(); event.stop(); return
        await super()._on_key(event)

    def action_select_all(self):
        super().action_select_all()
        self.copy_selection()

    def _watch_selection(self, selection):
        super()._watch_selection(selection)
        if not self._selecting:              # keyboard selection (shift+arrows, select all)
            self.copy_selection()

    async def _on_mouse_up(self, event):
        await super()._on_mouse_up(event)
        self.copy_selection()

    async def _on_mouse_release(self, event):
        await super()._on_mouse_release(event)
        self.copy_selection()

    def copy_selection(self):
        text = self.selected_text
        if not text:
            self._copied = None
        elif text != getattr(self, "_copied", None):
            self._copied = text
            self.app.copy_to_clipboard(text)

    def action_paste(self):
        self.app.paste_clipboard()

    def _on_paste(self, event):
        """Cmd+V in the terminal. Several lines are kept (shown as ⏎); an empty paste usually means
        the clipboard holds a picture, which the terminal can't type, so attach it instead."""
        event.stop()
        event.prevent_default()                  # Input's own handler would paste only line 1
        if not event.text.strip():
            return self.app.paste_clipboard(text=False)
        # iTerm's "Save to Temp File and Paste Path" (and Finder files) paste a path: show it as a token
        paths = attach.find(event.text, Path.home()) if "\n" not in event.text.strip() else []
        if paths and len(event.text.strip()) <= sum(len(str(p)) + 8 for p in paths):
            for p in paths:
                self.app.add_attachment(p)
            return
        self.replace(event.text.strip("\n").replace("\r\n", "\n").replace("\n", " ⏎ "), *self.selection)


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

    def replay(self, rows):
        self.app.replay(rows)

    def refresh(self):
        self.app.refresh_staff()

    def voice_changed(self):
        self.app.apply_voice_settings()

    def speak(self, text):
        self.app.speaker.say(text)

    def hush(self):
        self.app.speaker.stop()

    def vault_used(self, names):
        self.app.orb_highlight = set(names)

    def orb(self):
        self.app.open_orb(showcase=True)


def make_msg(speaker: str, text: str, kind: str):
    hue = HUE.get(speaker, "#8a8a8a")
    plain = kind.startswith(("plan", "/")) or kind == "error" or speaker in ("you", "system")
    if kind.startswith("/diff ") and text.startswith("diff --git"):
        body = Syntax(text, "diff", theme="monokai", background_color="#171717", word_wrap=True)
    else:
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
    ALLOW_SELECT = False      # mouse selection only in the prompt box (its own); Option-drag still works
    CSS = """
    Screen { background: #121212; }
    #top { height: 5; padding: 0 1; background: #1a1a1a; border-bottom: solid #2a2a2a; }
    #banner { width: 37; color: #d97757; text-style: bold; padding-top: 1; }
    #statuscol { width: 1fr; padding: 1 2 0 2; }
    #busy, #info { height: 1; color: #8a8a8a; }
    #top #ctx { width: 34; padding: 1 1 0 2; border-left: solid #2a2a2a; }
    #limits { width: 38; padding: 1 1 0 2; border-left: solid #2a2a2a; }
    #side { width: 42; padding: 1 1 0 1; border-right: solid #2a2a2a; }
    #seat { height: 5; padding: 0 1; margin-bottom: 1; background: #1c1714; border: round #3a2a22; }
    #seat.hot { border: round #d97757; background: #2a1d16; }
    .heading { color: #6c6c6c; text-style: bold; margin: 0 0 1 0; }
    #side .heading { margin: 0; }
    #staff-heading { width: auto; }
    #staff-heading:hover { color: #d97757; }
    #staff-menu { display: none; height: 1; width: 22; margin: 0 0 1 0; padding: 0 1;
                  background: #222222; border-left: tall #d97757; }
    #staff-menu:hover { background: #2a1d16; }
    .card { height: 4; margin-bottom: 1; padding: 0 1; background: #1a1a1a; }
    .card.has-mascot { height: 5; }
    .card .mascot { height: 3; padding-left: 21; }
    .card.offline { opacity: 50%; }
    .card.dragging { background: #2a1d16; }
    .card .row { height: 1; }
    .card .model { width: 18; margin-right: 1; }
    .card .grip { width: 1fr; }
    .card .line { height: 1; margin-top: 1; }
    .card.has-mascot .line { margin-top: 0; }
    #add-staff { height: 1; padding: 0 1; background: #161616; border: none; }
    #add-staff:hover { background: #2a1d16; }
    #feed { padding: 0 1; }
    .msg { margin: 1 0 0 0; padding: 0 1; background: #171717; height: auto;
           border-top: none; border-right: none; border-bottom: none; }
    .msg.you { background: #1f1f1f; }
    .fold { padding: 0; }
    #inputrow { height: auto; }
    #mic { width: 11; height: 3; margin: 0 0 0 1; background: #161616; }
    #mic:hover { background: #2a1d16; }
    #prompt { width: 1fr; margin: 0 1; border: tall #3a3a3a; background: #161616; }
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
        Binding("ctrl+t", "voice", "Talk", priority=True),
        Binding("ctrl+y", "copy_answer", "Copy answer", priority=True),
        Binding("ctrl+g", "editor", "Editor", priority=True),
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
        self.manager_state, self.manager_detail, self.manager_since = "idle", "", 0.0
        self.loading_models = True
        self.history = [h.split("\n\n## Attached files")[0] for h in self.office.room.history()]
        self.hist_pos: int | None = None      # index into history while browsing with ↑↓
        self.draft = ""
        self.run_started = 0.0
        self.pasted: dict[str, Path] = {}     # "[image 1]" → the file it stands for
        self.gemini_quota = ""
        self.show_mascots = self.office.state.get("mascots", True)
        # voice: push-to-talk listener, wake-word listener, and the reader
        self.voice_cfg = voice_settings(self.office)
        self.speaker = voice.Speaker(self.voice_cfg["voice"])
        self.listener: voice.Listener | None = None
        self.waker: voice.Listener | None = None
        self.voice_state = "off"            # off | starting | listening | wake
        self.mic_level = 0.0
        self.voice_turn = False             # the request being answered was spoken
        self.wake_until = 0.0               # "Jarvis" said alone: the next phrase is the request
        self.voice_draft = False            # the prompt holds words being heard
        self.heard = ""                     # words heard so far (the orb's caption)
        self.spoken_request = ""
        self.orb: orb_mod.Orb | None = None
        self.orb_highlight: set[str] = set()   # vault notes the current request uses
        self.orb_showcase = False           # /vault orb: stay open until a key
        self.orb_idle_since: float | None = None
        self.menu_kind = "cmd"              # the menu above the prompt: commands, or [[ notes
        self.note_names: list[str] = []     # for snapping misheard note names
        self.follow_until = 0.0             # until then you can just talk (reply, or cut in)
        self.voice_sent_at = 0.0
        self.explain_turn = False           # you asked for an explanation: read a long answer
        self.barging = False                # you started talking over it
        self.ears_failed = False
        self.pending_spoken = ""            # phrases heard, sent after a pause (you may go on)
        self.send_timer = None

    @property
    def main(self):
        """The dashboard screen, even while an overlay (the orb, the disco, a form) is on top.
        App.query_one only searches the screen in front."""
        return self.screen_stack[0]

    def q(self, selector, expect_type=None):
        return self.main.query_one(selector, expect_type) if expect_type else self.main.query_one(selector)

    def compose(self) -> ComposeResult:
        with Horizontal(id="top"):
            yield Static(BANNER, id="banner")
            with Vertical(id="statuscol"):
                yield StatusLine(id="busy")
                yield Static(id="info")
            yield Static(id="ctx")
            yield Static(id="limits")
        with Horizontal():
            with VerticalScroll(id="side"):
                yield Seat(id="seat")
                yield StaffHeading(id="staff-heading", classes="heading")
                yield StaffMenu(id="staff-menu")
                for name in AGENTS:
                    card = AgentCard(name)
                    self.cards[name] = card
                    yield card
                yield AddButton(id="add-staff")
            with Vertical():
                yield VerticalScroll(id="feed")
                yield OptionList(id="cmds")
                with Horizontal(id="inputrow"):
                    yield MicButton(id="mic")
                    yield PromptInput(placeholder="Ask the office…   / for commands · @claude @gpt … to chat with one"
                                            " · Ctrl+T talk · Ctrl+V a picture · ↑ history", id="prompt")
            with Vertical(id="panel"):
                yield Static(id="env")
                yield Static(id="conn")
                yield Label("OUTPUTS", classes="heading")
                yield ListView(id="outs")
        yield Footer()

    def on_mount(self):
        self.set_interval(0.1, self.tick)
        self.q("#prompt").focus()
        n = len(load_minutes().split("\n### ")) if load_minutes() else 0
        online = ", ".join(self.office.roster) or "nobody"
        self.add_msg("system", f"Office open. Manager: {self.office.manager_name}. Staff online: {online}.\n"
                               f"Memory: {n} earlier minutes loaded. Privacy guard on: "
                               f"{len(self.office.privacy.files())} private notes stay with fm.\n"
                               "Only the manager writes to you: worker results are folded (click to "
                               "open) and code lands in Outputs. /help explains everything.", "")
        missing = [n for n in AGENTS if n not in self.office.roster]
        if self.office.first_run:
            self.add_msg("system", "Welcome! First run, so here's a setup check. Type /help any time.", "")
            self.send("/doctor", echo=False)
        elif missing:
            self.add_msg("system", f"Not available: {', '.join(missing)}. /doctor says how to fix it.", "")
        for r in reversed(self.office.room.outputs()):
            self.add_output(r["path"], r["agent"], r["lines"])
        self.load_models()
        self.refresh_quota()
        self.set_interval(300, self.refresh_quota)
        self.update_panel()
        self.paint_title()
        self.tick()
        if self.voice_cfg["wake"]:
            self.start_wake()

    def paint_title(self):
        hue = TITLE_HUE.get(self.office.manager_name) or globals()["hue"](self.office.manager_name)
        self.q("#banner").styles.color = hue
        self.q(Seat).styles.border = ("round", hue)

    def on_resize(self, event):
        self.q("#panel").display = event.size.width >= 150
        self.q("#limits").display = event.size.width >= 140
        self.q("#ctx").display = event.size.width >= 110

    @work
    async def load_models(self):
        for name in self.cards:
            if AGENTS[name].available:
                await self.office.model_options(name)
                self.set_select_options(name)
        self.loading_models = False

    @work
    async def load_models_for(self, name: str):
        if AGENTS[name].available:
            await self.office.model_options(name)
            if name in self.cards:
                self.set_select_options(name)

    def open_add_staff(self):
        from staff_ui import AddStaff

        def done(result):
            if result and result.startswith("-"):
                self.add_msg("system", f"{result[1:]} left the staff.", "")
            elif result:
                a = AGENTS[result]
                self.add_msg("system", f"{result} joined the staff ({a.tier}). Try @{result} hello, or drag "
                             f"it onto the manager seat." if a.can_manage else
                             f"{result} joined the staff ({a.tier}). Try @{result} hello.", "")
            self.q("#prompt").focus()
        self.push_screen(AddStaff(), done)

    def set_select_options(self, name: str):
        try:
            sel = self.q(f"#sel-{name}", Select)
        except NoMatches:                 # a new card still mounting, or one just removed
            if name in self.cards and name in AGENTS:
                self.call_after_refresh(self.set_select_options, name)
            return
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
        try:
            self._tick()
        except NoMatches:                  # the timer fired while the app was closing
            pass

    def _tick(self):
        self.frame += 1
        for c in self.cards.values():
            if c.state == "working":
                c.frame = self.frame
                c.update_line()
        if self.manager_state == "working" or self.dragging:
            self.q(Seat).refresh()
        el = int(time.time() - self.started)
        self.q("#info", Static).update(Text.assemble(
            (datetime.now().strftime("%a %d %b  %H:%M"), "#8a8a8a"),
            (f"   session #{self.office.room.session_id} · open {el // 60}m{el % 60:02d}s", "#5a5a5a")))
        if self.frame % 10 == 1:
            self.update_panel()
        if self.voice_turn and (self.speaker.speaking or self.office.busy):
            self.follow_until = time.time() + voice.FOLLOW_UP
        if self.frame % 3 == 0:
            self.manage_ears()
        if self.voice_state != "off" or self.speaker.speaking or self.frame % 10 == 0:
            self.q("#mic", MicButton).refresh()
        busy = self.q("#busy", Static)
        if self.voice_state in ("listening", "starting") and self.listener:
            busy.update(Text.assemble(("● ", "bold #ff5f5f"), ("listening… ", "bold #ff8787"),
                                      ("talk, then pause to send · Ctrl+T sends now · esc cancels", "#6c6c6c")))
        elif time.time() < self.wake_until:
            busy.update(Text.assemble(("● ", "bold #87d787"), ("yes? ", "bold #87d787"),
                                      ("say your request", "#6c6c6c")))
        elif self.busy_text:
            t = Text.assemble((SPIN[self.frame % len(SPIN)] + " ", "#d97757"))
            working = [(n, c) for n, c in self.cards.items() if c.state == "working"]
            if self.manager_state == "working":
                t.append(f"manager {time.time() - self.manager_since:.0f}s · {self.manager_detail[:30]}   ",
                         style=TITLE_HUE.get(self.office.manager_name, "#d97757"))
            for n, c in working:
                t.append(f"{n} {time.time() - c.since:.0f}s", style=f"bold {hue(n)}")
                t.append(f" · {' '.join(c.detail.split())[:28]}   ", style="#8a8a8a")
            if not working and self.manager_state != "working":
                t.append(self.busy_text)
            t.append("esc to stop", style="#5a5a5a")
            busy.update(t)
        else:
            o = self.office
            who = (f" · manager {o.manager_name}" if o.mode == "manager"
                   else f" · {len(o.roster)} seats, no boss" if o.mode == "equal" else f" · {len(o.roster)} seats vote")
            busy.update(Text.assemble(("● ", "#87d787"), ("ready", "#b0b0b0"), "   ",
                                      (f" {o.mode.upper()} MODE ▾ ", f"bold {MODE_HUE[o.mode]} on #262626"),
                                      (who, "#6c6c6c"),
                                      (" · write ON" if o.write else "", "bold #e8a47c")))

    def update_panel(self):
        o = self.office
        home = str(config.WORKSPACE).replace(str(Path.home()), "~")
        p = o.privacy
        self.q("#env", Static).update(Text.assemble(
            ("ENVIRONMENT\n", "bold #6c6c6c"),
            ("  ▭ workspace  ", "#6c6c6c"), (f"{home}\n", ""),
            ("  ▤ vault      ", "#6c6c6c"), (f"{config.VAULT_DIR.parent.name}/{config.VAULT_DIR.name}\n", ""),
            ("  ★ manager    ", "#6c6c6c"), (f"{o.manager_name} · {AGENTS[o.manager_name].model or 'default'}\n", ""),
            ("  ⇄ mode       ", "#6c6c6c"), (f"{o.mode}\n", ""),
            ("  ⎇ project    ", "#6c6c6c"),
            (f"{o.project.name}" + (f" · {o.project.branch()}" if o.project.is_git else "") + "\n", ""),
            ("  ✎ write      ", "#6c6c6c"),
            ("ON" if o.write else "off", "bold #e8a47c" if o.write else ""),
            ((f" · {len(o.bench.pending)} to apply" if o.bench and o.bench.pending
              else " · tested" if o.write and o.test_cmd else "") + "\n", "#e8a47c"),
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
        self.q("#ctx", Static).update(Text.assemble(
            ("CONTEXT ", "bold #6c6c6c"), (f"{frac:>3.0%} ", "#b0b0b0"),
            (bar(frac, 14), "#7c6cf0" if frac < 0.8 else "#ff8787"), "\n",
            (f"{used / 1000:.1f}k/" + (f"{window / 1e6:g}M" if window >= 1_000_000 else f"{window // 1000}k")
             + f" · {calls} calls · {tokens / 1000:.1f}k tok", "#6c6c6c")))
        self.update_limits()
        errs = {r["agent"] for r in o.room.db.execute(
            "SELECT agent FROM calls WHERE session_id=? AND id IN (SELECT MAX(id) FROM calls "
            "WHERE session_id=? GROUP BY agent) AND ok=0", (o.room.session_id, o.room.session_id))}
        online = [n for n in AGENTS if n in o.roster]
        t = Text.assemble(("CONNECTORS", "bold #6c6c6c"),
                          (f"  {len(online)} on · {len(AGENTS) - len(online)} off\n", "#b0b0b0"))
        for n, a in AGENTS.items():
            dot, col = ("✗", "#ff5f5f") if n in errs else ("●", "#87d787") if n in o.roster else ("○", "#444444")
            t.append(f"  {dot} ", style=col)
            t.append(f"{n:<7}", style=hue(n))
            t.append(f"{a.tier:<6}{a.binary.rsplit('/', 1)[-1]}\n", style="#6c6c6c")
        self.q("#conn", Static).update(t)

    def set_mascots(self, on: bool):
        """The ✓ show mascots tick under STAFF ▾ (saved)."""
        self.show_mascots = on
        self.office.state["mascots"] = on
        st.save(self.office.state)
        for c in self.cards.values():
            c.show_mascot(on)

    def update_limits(self):
        """Subscription limits: Claude reports them while it runs; agy usage is read now and then."""
        c = LIMITS.get("claude") or {}
        t = Text.assemble(("LIMITS  ", "bold #6c6c6c"), ("claude ", hue("claude")))
        if c:
            for i, key in enumerate(k for k in ("five_hour", "seven_day") if k in c):
                used = c[key].get("used")
                label = {"five_hour": "5h", "seven_day": "7d"}[key]
                if i:
                    t.append(" · ", style="#5a5a5a")
                t.append(f"{label} ", style="#6c6c6c")
                t.append(f"{used:.0%}" if isinstance(used, (int, float)) else "?",
                         style="#ff8787" if isinstance(used, (int, float)) and used >= 0.8 else "#b0b0b0")
            t.append(" used", style="#6c6c6c")
        else:
            t.append("after its first call", style="#5a5a5a")
        t.append("\n        ")
        if "gemini" in self.office.roster:
            t.append("gemini ", style=hue("gemini"))
            t.append(self.gemini_quota or "checking…", style="#b0b0b0" if self.gemini_quota else "#5a5a5a")
        self.q("#limits", Static).update(t)

    @work(exclusive=True, group="quota")
    async def refresh_quota(self):
        q = await AGENTS["gemini"].quota() if "gemini" in self.office.roster else None
        if q:     # "Weekly Limit Remaining 89% (resets 10 Dec)" → "89% left this week"
            m = re.search(r"(\d+%)", q)
            self.gemini_quota = f"{m.group(1)} left this week" if m and "remain" in q.lower() else q[:30]
        self.update_limits()

    def add_msg(self, speaker, text, kind=""):
        feed = self.q("#feed", VerticalScroll)
        feed.mount(make_msg(speaker, text, kind))
        feed.scroll_end(animate=False)
        self.speak_reply(speaker, text, kind)

    def add_output(self, path, agent, lines):
        item = ListItem(Label(Text.assemble((str(path).rsplit('/', 1)[-1], HUE.get(agent, "")),
                                            (f"  {lines} lines", "#5a5a5a"))))
        item.path = str(path)
        self.q("#outs", ListView).insert(0, [item])

    @on(ListView.Selected, "#outs")
    def open_output(self, event: ListView.Selected):
        path = getattr(event.item, "path", None)
        if path:
            cmd = ["code", path] if shutil.which("code") else ["open", path]
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def set_agent(self, name, state, detail=""):
        if name == "manager":
            if state == "working" and self.manager_state != "working":
                self.manager_since = time.time()
            self.manager_state, self.manager_detail = state, detail
            self.q(Seat).refresh()
        elif name in self.cards:
            card = self.cards[name]
            if state == "working" and card.state != "working":
                card.since = time.time()
            card.state, card.detail = state, detail
            card.update_line()

    def refresh_staff(self):
        self.q(Seat).refresh()
        for name in [n for n in self.cards if n not in AGENTS]:        # removed staff
            self.cards.pop(name).remove()
        for name in [n for n in AGENTS if n not in self.cards]:         # new staff
            card = AgentCard(name)
            self.cards[name] = card
            self.q("#side").mount(card, before=self.q("#add-staff"))
            self.load_models_for(name)
        for name, card in self.cards.items():
            if not card.is_mounted or not card.children:
                continue
            card.update_line()
            if not self.loading_models and AGENTS[name].available:
                self.set_select_options(name)
        self.update_panel()
        self.paint_title()

    # ---- drag a staff name onto the seat ----
    def drag_start(self, name):
        self.dragging = name
        self.cards[name].add_class("dragging")
        self.q(Seat).refresh()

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
        self.q(Seat).set_class(self._over_seat(x, y), "hot")

    def drag_end(self, x, y):
        name, self.dragging = self.dragging, None
        seat = self.q(Seat)
        seat.remove_class("hot")
        if name:
            self.cards[name].remove_class("dragging")
            if self._over_seat(x, y) and name != self.office.manager_name:
                err = self.office.set_manager(name)
                self.add_msg("system", err or f"{name} is now the manager.", "error" if err else "")
        seat.refresh()

    @on(Select.Changed)
    def model_changed(self, event: Select.Changed):
        if not (event.select.id or "").startswith("sel-"):     # e.g. the add-staff form's dropdowns
            return
        name = event.select.id.removeprefix("sel-")
        if name not in AGENTS:
            return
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
        line = event.value.replace(" ⏎ ", "\n").strip()
        menu = self.q("#cmds", OptionList)
        if menu.has_class("open") and self.menu_kind == "note":
            self.menu_complete()                 # Enter picks the note; Enter again sends
            return
        if menu.has_class("open") and menu.highlighted is not None:
            line = "/" + menu.get_option_at_index(menu.highlighted).id
        self.close_menu()
        event.input.value = ""
        self.voice_turn = self.voice_draft = False
        self.office.reply_note = ""
        if disco.is_trigger(line):
            return self.party()
        if line:
            self.send(self.expand_pasted(line), shown=line)

    # ---- clipboard ----
    def copy_to_clipboard(self, text: str):
        """Textual copies with an escape code that iTerm blocks unless "Applications in terminal
        may access clipboard" is on, so also copy the macOS way."""
        super().copy_to_clipboard(text)
        try:
            subprocess.run(config.CLIPBOARD_CMD, input=text, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass

    def paste_clipboard(self, text: bool = True):
        """Ctrl+V: a picture or a file copied in Finder becomes [image N] / [file N] in the prompt
        (sent as an attachment); otherwise the clipboard's text is pasted."""
        prompt = self.q("#prompt", Input)
        try:
            path = attach.clipboard_file(self.office.session_dir() / "attachments")
        except (OSError, subprocess.SubprocessError):
            path = None
        if path:
            self.add_attachment(path)
        elif text:
            try:
                clip = subprocess.run(["pbpaste"], capture_output=True, text=True, timeout=5).stdout
            except (OSError, subprocess.SubprocessError):
                clip = self.clipboard
            if clip.strip():
                prompt.replace(clip.strip("\n").replace("\r\n", "\n").replace("\n", " ⏎ "),
                               *prompt.selection)
        else:
            self.notify("Nothing to paste: no picture or file on the clipboard.", timeout=3)

    def add_attachment(self, path: Path):
        """Put [image N] / [file N] at the cursor; it becomes the attachment when sent."""
        prompt = self.q("#prompt", Input)
        kind = "image" if path.suffix.lower() in attach.IMAGES else "file"
        token = f"[{kind} {len(self.pasted) + 1}]"
        self.pasted[token] = path
        pad = "" if not prompt.value or prompt.value[:prompt.cursor_position].endswith(" ") else " "
        prompt.replace(f"{pad}{token} ", *prompt.selection)
        self.notify(f"{token} {path.name} attached. It's sent with your message.", timeout=4)

    def expand_pasted(self, line: str) -> str:
        """[image 1] → @"/path/to/pasted-1.png", which the attachment code picks up."""
        for token, path in self.pasted.items():
            line = line.replace(token, f'@"{path}"')
        return line

    def party(self):
        """🪩 Easter egg: nothing is sent to the office, the staff just dance for a bit."""
        if isinstance(self.screen, disco.DiscoScreen):
            return
        dancers = [(n, hue(n)) for n in AGENTS if n in self.office.roster] or [("manager", hue("manager"))]
        self.push_screen(disco.DiscoScreen(dancers), lambda _: (self.paint_title(),
                                                                self.q("#prompt").focus()))

    # ---- slash-command menu: opens while you type the command word ----
    @on(Input.Changed, "#prompt")
    def typed(self, event: Input.Changed):
        v = event.value
        self.hist_pos = None
        menu = self.q("#cmds", OptionList)
        start = v.rfind("[[")
        if start >= 0 and "]]" not in v[start:] and not self.voice_draft:
            found = vault.complete(v[start + 2:], self.office.privacy)
            if not found:
                return self.close_menu()
            menu.clear_options()
            menu.add_options([Option(Text.assemble(("[[", "#6c6c6c"), (n.name, "bold #ffcf6a"), ("]]", "#6c6c6c"),
                                                   ("   private: only local seats" if n.private else "", "#7a7a7a")),
                                     id=n.name) for n in found])
            menu.highlighted = 0
            self.menu_kind = "note"
            return menu.add_class("open")
        self.menu_kind = "cmd"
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
        self.q("#cmds", OptionList).remove_class("open")

    def menu_move(self, step: int) -> bool:
        menu = self.q("#cmds", OptionList)
        if not menu.has_class("open") or not menu.option_count:
            return False
        menu.highlighted = ((menu.highlighted or 0) + step) % menu.option_count
        return True

    def menu_complete(self) -> bool:
        menu = self.q("#cmds", OptionList)
        if not menu.has_class("open") or menu.highlighted is None:
            return False
        prompt = self.q("#prompt", Input)
        picked = menu.get_option_at_index(menu.highlighted).id
        if self.menu_kind == "note":
            v = prompt.value
            prompt.value = v[:v.rfind("[[")] + f"[[{picked}]] "
            self.close_menu()
        else:
            prompt.value = "/" + picked + " "
        prompt.cursor_position = len(prompt.value)
        return True

    @on(OptionList.OptionSelected, "#cmds")
    def picked(self, event: OptionList.OptionSelected):
        if self.menu_kind == "note":
            self.menu_complete()
            return self.q("#prompt").focus()
        self.close_menu()
        prompt = self.q("#prompt", Input)
        prompt.value = ""
        prompt.focus()
        self.send("/" + event.option.id)

    def send(self, line: str, echo: bool = True, shown: str | None = None, kind: str = ""):
        if echo:
            shown = shown or line
            self.add_msg("you", shown, kind)
            if not self.history or self.history[-1] != shown:
                self.history.append(shown)
        self.hist_pos = None
        self.run_worker(self.run_line(line), group="office" if is_long(line) else "cmd")

    async def run_line(self, line: str):
        t0 = time.time()
        try:
            if await dispatch(self.office, line) == "quit":
                self.busy_text = "closing"
                self.set_timer(1.2, self.exit)
                return
            if is_long(line) and time.time() - t0 >= config.NOTIFY_AFTER_S:
                self.notify_done(time.time() - t0)
        finally:
            if not self.office.busy and self.busy_text != "closing":
                self.busy_text = ""
                for c in self.cards.values():
                    if c.state == "working":
                        c.state, c.detail = "idle", ""
                        c.update_line()
                if self.manager_state == "working":
                    self.set_agent("manager", "idle")

    # ---- prompt history (↑↓ when the command menu is closed) ----
    def history_move(self, step: int) -> bool:
        prompt = self.q("#prompt", Input)
        if not self.history or (self.hist_pos is None and step > 0):
            return False
        if self.hist_pos is None:
            self.draft = prompt.value
            self.hist_pos = len(self.history)
        self.hist_pos = max(0, min(len(self.history), self.hist_pos + step))
        value = self.draft if self.hist_pos == len(self.history) else self.history[self.hist_pos]
        if self.hist_pos == len(self.history):
            self.hist_pos = None
        with prompt.prevent(Input.Changed):
            prompt.value = value.replace("\n", " ⏎ ") if "\n" in value else value
        prompt.cursor_position = len(prompt.value)
        return True

    def notify_done(self, secs: float):
        """A long run finished: ring the bell and post a macOS notification (no content, just that)."""
        self.bell()
        if shutil.which("osascript"):
            subprocess.Popen(["osascript", "-e", f'display notification "Done after {secs:.0f}s" '
                              'with title "AI Office" sound name "Glass"'],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def replay(self, rows):
        """Show an earlier session's conversation after /resume."""
        self.action_clear()
        for r in rows:
            sp, kind, body = r["speaker"], r["kind"], r["content"]
            if sp == "you" and kind == "prompt":
                self.add_msg("you", body.split("\n\n## Attached files")[0], "")
            elif sp == "manager" and kind == "final":
                self.add_msg("manager", self.office.extract_outputs("manager", body, save_new=False)[0], "final")
            elif sp == "manager" and kind == "plan":
                self.add_msg("manager", body, f"plan · round {r['round']}")
            elif kind in ("result", "review") and sp in AGENTS:
                shown = self.office.extract_outputs(sp, body, save_new=False)[0]
                self.add_msg(sp, shown, f"round {r['round']}" if r["round"] else kind)
            elif kind == "error":
                self.add_msg(sp, body, "error")
        outs = self.q("#outs", ListView)
        outs.clear()
        for r in reversed(self.office.room.outputs()):
            self.add_output(r["path"], r["agent"], r["lines"])

    # ---- actions ----
    def action_copy_answer(self):
        self.send("/copy", echo=False)

    def action_editor(self):
        """Ctrl+G: write a long prompt in $VISUAL / $EDITOR, then send it."""
        prompt = self.q("#prompt", Input)
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "nano"
        fd, path = tempfile.mkstemp(prefix="office-", suffix=".md")
        with os.fdopen(fd, "w") as f:
            f.write(prompt.value)
        try:
            with self.suspend():
                subprocess.run([*editor.split(), path])
            text = open(path, encoding="utf-8").read().strip()
        except Exception as e:
            self.add_msg("system", f"Couldn't open {editor}: {e}. Set $EDITOR.", "error")
            return
        finally:
            os.unlink(path)
        prompt.value = ""
        if text:
            self.send(text)

    def run_active(self) -> bool:
        return any(w.group == "office" and w.is_running for w in self.workers)

    def action_stop(self):
        if self.q("#cmds").has_class("open"):
            return self.close_menu()
        if self.listener and self.listener.running:
            return self.cancel_listening()
        if self.speaker.speaking:
            return self.speaker.stop()
        if self.run_active():
            self.workers.cancel_group(self, "office")
            self.office.room.post("system", "note", "stopped by the user")
            self.add_msg("system", "Stopped.", "")

    def action_clear(self):
        self.q("#feed", VerticalScroll).remove_children()

    def action_panel(self):
        panel = self.q("#panel")
        panel.display = not panel.display

    def action_end(self):
        if self.run_active():
            self.action_stop()
            self.set_timer(0.3, lambda: self.send("/end"))
        else:
            self.send("/end")

    def action_quit_now(self):
        self.office.shutdown()
        self.exit()

    def on_unmount(self):
        self.speaker.stop()
        for lst in (self.listener, self.waker):
            if lst:
                lst.cancel()

    # ---- voice ("Jarvis") ----
    def action_voice(self):
        """Ctrl+T / the mic: start listening; pressed again while listening, send what was heard."""
        if self.listener and self.listener.running:
            self.voice_state = "starting"     # until the final words arrive
            return self.listener.finish()
        if self.voice_state == "starting":
            return
        self.speaker.stop()
        self.wake_until = 0.0
        if self.waker:                         # one listener at a time; the wake word resumes after
            self.waker.cancel()
            self.waker = None
        self.voice_state = "starting"
        self.heard = ""
        lst = voice.Listener(lambda ev: self._from_voice(ev, "ptt", lst), locale=self.voice_cfg["locale"],
                             hints=self.voice_hints(), pause=self.voice_cfg["pause"])
        self.listener = lst
        self._start_listener(self.listener)
        self.open_orb()

    @work(thread=True, group="voice")
    def _start_listener(self, listener: "voice.Listener"):
        err = listener.start()                 # builds bin/listen the first time (a few seconds)
        if err:
            self.call_from_thread(self._voice_failed, listener, err)

    def _voice_failed(self, listener, err: str):
        if listener is self.listener:
            self.listener, self.voice_state = None, ("wake" if self.waker else "off")
        elif listener is self.waker:
            self.waker = None
            self.voice_state = "off" if not self.listener else self.voice_state
        self.add_msg("system", err, "error")

    def _from_voice(self, ev: dict, src: str, lst=None):
        try:
            self.call_from_thread(self.on_voice, ev, src, lst)
        except Exception:                     # the app is closing
            pass

    def on_voice(self, ev: dict, src: str, lst=None):
        if lst is not None and lst is not (self.listener if src == "ptt" else self.waker):
            return                                  # an old listener we already let go of
        t = ev.get("type")
        if ev.get("text"):
            ev = {**ev, "text": voice.fix_names(ev["text"], self.note_names)}
        if t == "level":
            self.mic_level = float(ev.get("v", 0))
            return
        if t in ("needs-model", "error"):
            msg = NEEDS_MODEL if t == "needs-model" else "Voice: " + ev.get("message", "something went wrong")
            if src == "wake":
                self.voice_cfg["wake"] = False         # don't retry until /voice wake on
                self.ears_failed = True
                msg += "\nThe wake word and talk-over are paused."
            return self.add_msg("system", msg, "error")
        if src == "ptt":
            return self._ptt_event(t, ev)
        return self._wake_event(t, ev)

    def _ptt_event(self, t: str, ev: dict):
        prompt = self.q("#prompt", Input)
        if t == "ready":
            self.voice_state = "listening"
        elif t == "partial":
            self.voice_draft = True
            self.heard = ev.get("text", "")
            prompt.value = self.heard
            prompt.cursor_position = len(prompt.value)
        elif t == "final":
            text = ev.get("text", "").strip()
            self.heard = text
            if self.voice_draft:
                prompt.value = ""
            self.voice_draft = False
            if text:
                self.voice_send(text)
            else:
                self.notify("Didn't catch anything.", timeout=2)
        elif t == "exit":
            self.listener = None
            self.mic_level = 0.0
            self.voice_state = "wake" if self.waker and self.waker.running else "off"
            self.manage_ears()

    def _voice_busy(self) -> bool:
        return self.voice_turn and self.office.busy

    def _open_mic(self) -> bool:
        """Can you talk without the wake word right now? Just after "Jarvis", and (with talk-over on)
        while it answers a spoken request, while it reads the answer, and for a few seconds after."""
        now = time.time()
        if now < self.wake_until:
            return True
        return bool(self.voice_cfg.get("followup", True) and self.voice_turn and
                    (self.speaker.speaking or self._voice_busy() or now < self.follow_until))

    def _wake_event(self, t: str, ev: dict):
        """The always-on listener: the wake word, talking over a reply, and follow-ups."""
        prompt = self.q("#prompt", Input)
        text = ev.get("text", "").strip()
        if t == "ready":
            if not self.listener:
                self.voice_state = "wake"
            return
        if t == "exit":
            self.waker = None
            self.barging = False
            if not self.listener:
                self.voice_state = "off"
            return
        if t not in ("partial", "final"):
            return
        req = voice.after_wake(text)
        if req is None and (self._open_mic() or self.pending_spoken):
            if not self.barging and not self.pending_spoken:      # mid-request, every word counts
                if voice.is_echo(text, self.speaker.recent()):
                    return                              # its own voice, picked up by the mic
                # a few words before it counts: the room's noise shouldn't stop a run
                if len(text.split()) < (3 if self._voice_busy() and not self.speaker.speaking else 2):
                    return
            req = text
        if req is None:
            return
        if t == "partial":
            if self.voice_draft or not prompt.value:
                self.speaker.stop()                     # you're talking: it goes quiet
                self.barging = True
                self.voice_draft = True
                self.heard = (self.pending_spoken + " " + req).strip()
                prompt.value = self.heard
                prompt.cursor_position = len(prompt.value)
                if self.send_timer:                     # still talking: don't send yet
                    self.send_timer.stop()
                    self.send_timer = None
                self.open_orb()
            return
        self.speaker.stop()
        if not req.strip(" .,!?") and not self.pending_spoken:
            self.wake_until = time.time() + 8
            self.heard = ""
            self.open_orb()
            return
        self.wake_until = 0.0
        if not self.pending_spoken and req.strip(" .,!?").lower() in (
                "stop", "quiet", "be quiet", "shut up", "never mind", "cancel", "that's all", "thanks", "thank you"):
            self._clear_draft()
            self.follow_until = 0.0
            return
        # wait for a pause before sending: the speech engine ends a phrase at every breath
        self.pending_spoken = (self.pending_spoken + " " + req).strip()
        self.heard = self.pending_spoken
        prompt.value = self.pending_spoken
        self.voice_draft = True
        if self.send_timer:
            self.send_timer.stop()
        self.send_timer = self.set_timer(self.voice_cfg["pause"], self._flush_spoken)

    def _clear_draft(self):
        if self.voice_draft:
            self.q("#prompt", Input).value = ""
        self.voice_draft = self.barging = False

    def _flush_spoken(self):
        text, self.pending_spoken, self.send_timer = self.pending_spoken, "", None
        self._clear_draft()
        if text.strip(" .,!?"):
            self.voice_send(text)

    def manage_ears(self):
        """Keep the always-on listener running exactly when it's needed: with the wake word on, or
        (talk-over) around a spoken request. Push-to-talk has the mic to itself."""
        if self.listener and self.listener.running:
            return
        want = not self.ears_failed and (self.voice_cfg["wake"] or self._open_mic())
        if want and self.waker is None:
            self.start_wake()
        elif not want and self.waker is not None and not self.voice_draft:
            self.waker.cancel()
            self.waker = None
            if self.voice_state == "wake":
                self.voice_state = "off"

    def start_wake(self):
        if self.waker is not None:             # running, or still starting
            return
        lst = voice.Listener(lambda ev: self._from_voice(ev, "wake", lst), continuous=True,
                             locale=self.voice_cfg["locale"], hints=self.voice_hints(), pause=self.voice_cfg["pause"])
        self.waker = lst
        self._start_listener(self.waker)

    def voice_hints(self) -> list[str]:
        """Your note names and the AIs' names, so speech spells them right (on this Mac only)."""
        try:
            self.note_names = [n.name for n in vault.notes(self.office.privacy)]
        except OSError:
            self.note_names = []
        return voice.hints(self.note_names, list(AGENTS))

    def cancel_listening(self):
        if self.listener:
            self.listener.cancel()
        if self.voice_draft:
            self.q("#prompt", Input).value = ""
            self.voice_draft = False
        self.notify("Stopped listening.", timeout=2)

    def apply_voice_settings(self):
        """/voice changed a setting: use it now."""
        self.voice_cfg = voice_settings(self.office)
        self.speaker.voice = self.voice_cfg["voice"]
        if self.voice_cfg["wake"]:
            if not self.listener:
                self.start_wake()
        elif self.waker:
            self.waker.cancel()
            self.waker = None
            if not self.listener:
                self.voice_state = "off"

    def voice_send(self, text: str):
        """Send what was heard, as if typed. "at Claude, …" becomes @claude. If the office is still
        on your last spoken request, that run stops: when you sent it only moments ago (your sentence
        got cut off), the two halves go together; otherwise the new request replaces it."""
        text = text.strip()
        m = re.match(r"(?:at|@)\s*([A-Za-z][\w-]*)(?=[\s,:]|$)[\s,:]*(.*)", text, re.S | re.I)
        if m and m.group(1).lower() in AGENTS:
            text = f"@{m.group(1).lower()} {m.group(2)}".strip()
        if disco.is_trigger(text.strip(" .!?")):
            return self.party()
        if self.voice_turn and self.run_active():
            joined = time.time() - self.voice_sent_at < 12 and self.spoken_request
            if joined:
                text = self.spoken_request.rstrip(" .") + " " + text
            self.workers.cancel_group(self, "office")
            self.office.room.post("system", "note", "interrupted by a spoken request")
            self.notify("Got the rest of it, asking again." if joined else "Stopped that; on to the new one.",
                        timeout=3)
            return self.set_timer(0.4, lambda: self._voice_send_now(text))
        self._voice_send_now(text)

    def _voice_send_now(self, text: str):
        if self.office.busy:                 # the stopped run is still winding down
            return self.set_timer(0.3, lambda: self._voice_send_now(text))
        self.voice_turn = True
        self.voice_sent_at = time.time()
        self.explain_turn = voice.wants_detail(text)
        self.spoken_request, self.orb_highlight = text, set()
        self.office.reply_note = voice.style_note(text)
        self.send(self.expand_pasted(text), shown=text, kind="spoken")

    # ---- the orb ----
    def open_orb(self, showcase: bool = False):
        """Show the Jarvis orb over the office (unless /voice orb off, or another overlay is up)."""
        if orb_mod.JarvisScreen is None or (not showcase and not self.voice_cfg.get("orb", True)):
            return
        if isinstance(self.screen, orb_mod.JarvisScreen):
            self.orb_showcase = self.orb_showcase or showcase
            return
        if len(self.screen_stack) > 1:      # a form or the disco is open
            return
        if self.orb is None:
            self.orb = orb_mod.Orb(*vault.graph(self.office.privacy))
        self.orb_showcase, self.orb_idle_since = showcase, None
        self.push_screen(orb_mod.JarvisScreen(self.orb, self.orb_info), lambda _: self._orb_closed())

    def _orb_closed(self):
        self.orb_showcase = False
        self.follow_until = 0.0                # closing the orb ends the reply window
        self.q("#prompt").focus()

    def orb_info(self) -> dict:
        """What the orb shows now: called by JarvisScreen every frame."""
        hl = self.orb_highlight
        info = None
        if self.listener and self.voice_state in ("listening", "starting"):
            info = {"state": "listening", "level": self.mic_level, "label": "LISTENING",
                    "caption": self.heard or "go ahead, I'm listening"}
        elif self.voice_draft and self.waker:
            info = {"state": "listening", "level": self.mic_level, "label": "LISTENING", "caption": self.heard}
        elif time.time() < self.wake_until:
            info = {"state": "listening", "level": self.mic_level, "label": "YES?", "caption": "say your request"}
        elif self.speaker.speaking:
            info = {"state": "speaking", "level": 0.5, "label": "SPEAKING",
                    "caption": self.speaker.current + ("\n(talk to cut in)" if self.voice_cfg.get("followup", True)
                                                       else "\n(Ctrl+T to cut in)")}
        elif self.voice_turn and self.office.busy:
            who = self.office.manager_name if self.office.mode == "manager" else f"{self.office.mode} mode"
            info = {"state": "thinking", "label": f"WORKING · {who}", "caption": self.spoken_request}
        elif self.waker and self._open_mic() and self.voice_turn:
            info = {"state": "listening", "level": self.mic_level, "label": "GO AHEAD",
                    "caption": "reply any time · any key to close"}
        elif self.orb_showcase:
            st_ = vault.stats(self.office.privacy)
            name = st_["root"].name if st_["root"] else "no vault"
            info = {"state": "idle", "label": f"{name.upper()} · {st_['notes']} notes · {st_['links']} links",
                    "caption": "Ctrl+T to talk · any key to close"}
        if info:
            self.orb_idle_since = None
            info["highlight"] = hl
            return info
        if self.orb_idle_since is None:
            self.orb_idle_since = time.time()
        return {"state": "idle", "label": "", "highlight": hl, "done": time.time() - self.orb_idle_since > 1.5}

    SAY_NAME = {"gpt": "G P T", "fm": "F M", "ollama": "Ollama"}

    def speak_reply(self, speaker: str, text: str, kind: str):
        """Read an answer aloud: replies to spoken requests (or every reply, per /voice replies)."""
        mode = self.voice_cfg["replies"]
        if mode == "off" or (mode == "voice" and not self.voice_turn) or not self.speaker.available:
            return
        head = kind.split(" · ")[0]
        limit = voice.DETAIL_LIMIT if self.explain_turn else voice.SPOKEN_LIMIT
        if speaker == "manager" and head in ("final", "quick"):
            self.speaker.say(voice.speakable(text, limit))
        elif speaker in AGENTS and head in ("direct", "equal"):
            name = self.SAY_NAME.get(speaker, speaker.capitalize())
            self.speaker.say(f"{name}: " + voice.speakable(text, limit // 2 if self.explain_turn else 350))
        elif speaker == "system" and kind == "council · vote":
            m = re.search(r"Council decision: (\w+)", text)
            if m:
                self.speaker.say(f"The council chose {self.SAY_NAME.get(m.group(1), m.group(1).capitalize())}'s "
                                 "strategy. Everyone's working on it now.")


if __name__ == "__main__":
    OfficeApp().run()
