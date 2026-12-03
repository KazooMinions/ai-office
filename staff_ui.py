"""The "+ add staff" form: hire an Ollama model, an OpenAI-compatible API, or any AI CLI."""
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, Label, Select, Static

import adapters
from adapters import AGENTS, AgentError

# Quick-fill for the API kind. Models are the providers' usual names; the model picker on the
# card lists whatever the API actually offers once the key works.
PRESETS = {
    "deepseek":   ("DeepSeek", "https://api.deepseek.com/v1", "deepseek-chat",
                   "strong, cheap reasoning and code; a different lab's opinion"),
    "openrouter": ("OpenRouter (hundreds of models)", "https://openrouter.ai/api/v1", "deepseek/deepseek-chat", ""),
    "groq":       ("Groq (very fast)", "https://api.groq.com/openai/v1", "llama-3.3-70b-versatile",
                   "very fast answers"),
    "mistral":    ("Mistral", "https://api.mistral.ai/v1", "mistral-large-latest", "European model, good at French"),
    "lmstudio":   ("LM Studio (local)", "http://localhost:1234/v1", "", "local model, private"),
    "ollamav1":   ("Ollama's OpenAI endpoint (local)", "http://localhost:11434/v1", "", "local model, private"),
}

KIND_OPTIONS = [("Ollama model: runs on this Mac", "ollama"),
                ("OpenAI-compatible API: OpenRouter, Groq, DeepSeek, LM Studio…", "api"),
                ("Any AI command-line tool", "cli")]


class AddStaff(ModalScreen):
    CSS = """
    AddStaff { align: center middle; background: rgba(0,0,0,0.6); }
    #box { width: 84; height: auto; max-height: 95%; padding: 1 2; background: #1a1a1a;
           border: round #d97757; }
    #fields { height: auto; max-height: 24; }
    #box .title { color: #d97757; text-style: bold; }
    #box .hint { color: #6c6c6c; }
    #box Label { color: #9a9a9a; margin-top: 1; }
    #box Input, #box Select { margin: 0; }
    #box Input, #box Select { width: 100%; }
    #box .group { height: auto; }
    #buttons { height: 3; min-height: 3; margin-top: 1; }
    #buttons Button { height: 3; min-width: 10; }
    #buttons Button { margin-right: 2; }
    #msg { margin-top: 1; height: auto; }
    #fire-row { height: 3; margin-top: 1; }
    #fire-row Select { width: 30; }
    """
    BINDINGS = [("escape", "cancel", "Cancel")]

    def compose(self) -> ComposeResult:
        custom = [n for n, a in AGENTS.items() if a.custom]
        with Vertical(id="box"):
          yield Static("ADD STAFF   a new seat with its own card, model picker and @name", classes="title")
          with VerticalScroll(id="fields"):
              yield Label("Kind")
              yield Select(KIND_OPTIONS, value="ollama", allow_blank=False, id="kind")
              yield Label("Name (you'll type @name)")
              yield Input(placeholder="e.g. llama", id="name")
              with Vertical(id="f-ollama", classes="group"):
                  yield Label("Model")
                  yield Select([], id="omodel", prompt="loading installed models…")
                  yield Static("More models: `ollama pull qwen3` etc. in a terminal, then reopen this.",
                               classes="hint")
              with Vertical(id="f-api", classes="group"):
                  yield Label("Preset (fills in the URL and model)")
                  yield Select([(v[0], k) for k, v in PRESETS.items()], id="preset", prompt="choose one, or type below")
                  yield Label("Base URL")
                  yield Input(placeholder="https://openrouter.ai/api/v1   or   http://localhost:1234/v1", id="base")
                  yield Label("Model")
                  yield Input(placeholder="e.g. deepseek/deepseek-chat", id="amodel")
                  yield Label("API key (kept in your macOS Keychain; leave empty for local servers)")
                  yield Input(password=True, placeholder="paste the key", id="key")
              with Vertical(id="f-cli", classes="group"):
                  yield Label("Command: the prompt goes to stdin, or write {prompt} where it belongs")
                  yield Input(placeholder="e.g. llm -m mistral", id="command")
                  yield Checkbox("Runs entirely on this Mac (then it may see private notes)", id="local")
              yield Label("Good at (what the manager is told)")
              yield Input(placeholder="e.g. quick drafts, Spanish, SQL", id="good")
              yield Checkbox("Can sit in the manager seat", id="manage")
          yield Static("", id="msg")
          with Horizontal(id="buttons"):
              yield Button("Test", id="test")
              yield Button("Add", id="add", variant="primary")
              yield Button("Cancel", id="cancel")
          if custom:
              yield Label("Remove added staff")
              with Horizontal(id="fire-row"):
                  yield Select([(n, n) for n in custom], allow_blank=False, value=custom[0], id="fire")
                  yield Button("Remove", id="remove", variant="error")

    def on_mount(self):
        self.show_kind("ollama")
        self.load_ollama()
        self.query_one("#name", Input).focus()

    @work
    async def load_ollama(self):
        names = await AGENTS["ollama"].list_models() if "ollama" in AGENTS else []
        sel = self.query_one("#omodel", Select)
        if names:
            sel.set_options([(n, n) for n in names])
            sel.value = names[0]
        else:
            sel.set_options([("no models (is Ollama running?)", "")])

    def show_kind(self, kind):
        for k in ("ollama", "api", "cli"):
            self.query_one(f"#f-{k}").display = k == kind

    @on(Select.Changed, "#preset")
    def preset_changed(self, event):
        if event.value not in PRESETS:
            return
        label, base, model, good = PRESETS[event.value]
        self.query_one("#base", Input).value = base
        self.query_one("#amodel", Input).value = model
        name = self.query_one("#name", Input)
        if not name.value:
            name.value = event.value[:12] if event.value not in ("ollamav1", "lmstudio") else ""
        if good and not self.query_one("#good", Input).value:
            self.query_one("#good", Input).value = good

    @on(Select.Changed, "#kind")
    def kind_changed(self, event):
        self.show_kind(event.value)

    def say(self, text, ok=None):
        color = {True: "#87d787", False: "#ff8787"}.get(ok, "#b0b0b0")
        self.query_one("#msg", Static).update(f"[{color}]{text}[/]")

    def spec(self) -> dict:
        v = lambda i: self.query_one(f"#{i}").value
        kind = v("kind")
        spec = {"kind": kind, "name": (v("name") or "").strip().lower(), "strengths": v("good").strip(),
                "can_manage": v("manage")}
        if kind == "ollama":
            spec["model"] = v("omodel") or None
        elif kind == "api":
            spec.update(base=v("base").strip(), model=v("amodel").strip())
        else:
            spec.update(command=v("command").strip(), local=v("local"))
        return spec

    @on(Button.Pressed, "#test")
    async def do_test(self):
        spec = dict(self.spec(), name=self.spec()["name"] or "test")
        try:
            agent = adapters.build(spec)
        except AgentError as e:
            return self.say(str(e), False)
        if not agent.available:
            return self.say(f"{agent.binary} isn't installed.", False)
        key = self.query_one("#key", Input).value.strip()
        if key and isinstance(agent, adapters.APIAgent):
            agent._test_key = key
        self.say(f"asking {agent.model or agent.binary} for a pong…")
        self.run_test(agent)

    @work(exclusive=True)
    async def run_test(self, agent):
        try:
            r = await agent.ask("Reply with exactly: pong", timeout=120)
            self.say(f"✓ works: {str(r)[:60]!r}  ({agent.tier} tier)", True)
        except AgentError as e:
            self.say(f"✗ {e}", False)

    @on(Button.Pressed, "#add")
    def do_add(self):
        spec = self.spec()
        key = self.query_one("#key", Input).value.strip() if spec["kind"] == "api" else ""
        err = self.app.office.add_staff(spec, api_key=key or None)
        if err:
            return self.say(err, False)
        self.dismiss(spec["name"])

    @on(Button.Pressed, "#remove")
    def do_remove(self):
        name = self.query_one("#fire", Select).value
        err = self.app.office.remove_staff(name)
        if err:
            return self.say(err, False)
        self.dismiss(f"-{name}")

    @on(Button.Pressed, "#cancel")
    def action_cancel(self):
        self.dismiss(None)
