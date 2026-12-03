# AI Office

A terminal "office" where you post a request, and Claude (as senior manager) splits it into tasks, hands them to other AI agents, reviews their work, and reports back. Everyone shares one room, and a full-screen dashboard shows who is working on what.

Each agent runs through its **official CLI in headless mode** on your own subscription. No API keys, and no tokens pulled out of the CLIs.

| Seat | CLI | Good at |
|---|---|---|
| manager | `claude -p` (Claude Code) | planning, delegating, reviewing |
| claude | `claude -p` | reasoning, critique, code review |
| gemini | `agy -p` (Antigravity CLI) | long documents, research, summaries |
| gpt | `codex exec` (Codex CLI) | code, math, a second opinion |

Any seat whose CLI isn't installed is left out of the roster.

## Setup

```bash
git clone https://github.com/KazooMinions/ai-office.git ~/Documents/ai-office
cd ~/Documents/ai-office
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp config_local.example.py config_local.py      # set your vault path
ln -s "$PWD/bin/office" ~/.local/bin/office      # any folder on your PATH
```

Sign in to each CLI once, interactively: `claude`, `agy`, `codex login`.

## Use

```bash
office            # full-screen dashboard
office --plain    # plain terminal version
```

Type a request and the manager takes it from there. `@gemini …` (or `@gpt`, `@claude`) asks one agent directly.

| Command | Does |
|---|---|
| `/help [cmd]` | list commands, or explain one |
| `/usage [session\|today\|all]` | calls, time and tokens per agent, plus the last limit hit |
| `/agents` | who's installed, CLI versions, errors |
| `/ping [agent…]` | tiny test call to check login and limits |
| `/tasks [all]` | what the manager delegated and the status of each task |
| `/brief [save]` | the briefing a new agent would read; `save` writes `Briefing.md` to the vault |
| `/minutes` | write meeting minutes to the vault now |
| `/rounds [N]` | worker-round cap for this session (default 3) |
| `/clear`, `/end`, `/quit` | clear the feed · save minutes and quit · quit |

Commands that don't call a model work even while a request is running. Keys: **Esc** stops a run, **Ctrl+E** saves minutes and quits, **Ctrl+Q** quits, **Ctrl+L** clears the feed.

## How it works

- `adapters.py`: one async wrapper per CLI, all with the same interface `ask(prompt, context) -> Result`. Every worker is read-only.
- `room.py`: SQLite log of messages, tasks and every CLI call (`office.db`, never committed).
- `office.py`: the manager loop (plan → parallel workers → review → final), with a hard round cap.
- `commands.py`: the command registry. Both front ends send every typed line to `dispatch()`.
- `tui.py`: the Textual dashboard.
- Memory: `/end` writes meeting minutes to your Obsidian vault, and the next session loads the newest ones.

Claude calls run with `--strict-mcp-config` and a short custom system prompt. Without these, each headless call loads Claude Code's full system prompt and every MCP server you have configured, which measured roughly 85k tokens for a one-word reply.

## Tests

```bash
.venv/bin/python tests/test_office.py
```

Uses fake agents and a temporary database, and calls no CLI.

## House rules for agents

Agents critique essays but never rewrite essay prose. Agents never modify files. Edit `HOUSE_RULES` in `config.py` to change these.
