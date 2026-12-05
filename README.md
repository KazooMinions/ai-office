# AI Office

A terminal "office": you post a request, a manager model splits it into tasks, hands them to other AI agents, reviews their work and reports back. Everyone shares one room, and a full-screen dashboard shows who is working on what, live.

Each agent runs through its **official CLI in headless mode** on your own subscription. No API keys, and no tokens pulled out of the CLIs.

| Seat | CLI | Good at |
|---|---|---|
| manager | any of the cloud seats below | planning, delegating, reviewing |
| claude | `claude -p` (Claude Code) | reasoning, critique, code review |
| gemini | `agy -p` (Antigravity CLI) | long documents, research, summaries |
| gpt | `codex exec` (Codex CLI) | code, math, a second opinion |
| ollama | local open models via Ollama (Gemma, Llama…) | private work with a real context window; free, no limits |
| fm | Apple's on-device Foundation Model (`fm respond`) | private notes, quick small tasks |

Any seat whose CLI isn't installed is left out. Click **＋ add staff** under the cards (or use `/staff`) to add more: see [Adding staff](#adding-staff). Any agent except fm (whose context is too small) can sit in the manager seat. To swap, drag its name onto the seat in the dashboard, or use `/manager gemini`. The AI OFFICE title takes the manager's color.

## Setup

```bash
git clone https://github.com/KazooMinions/ai-office.git ~/Documents/ai-office
cd ~/Documents/ai-office
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp config_local.example.py config_local.py      # set your vault path
ln -s "$PWD/bin/office" ~/.local/bin/office      # any folder on your PATH
office doctor                                    # checks everything below and says how to fix it
```

Sign in to each CLI once, interactively: `claude`, `agy`, `codex login`. For the Ollama seat, install [Ollama](https://ollama.com) and pull a model (`ollama pull gemma4`); the office talks to its server on `localhost:11434`. For the on-device seat (macOS 27 with Apple Intelligence on), accept Apple's license once with `sudo fm license`. On older macOS, build the fallback bridge: `swiftc -parse-as-library -O tools/fm_ask.swift -o bin/fm-ask`.

## Use

```bash
office            # the dashboard
office --plain    # plain terminal version
```

Type a request. The office has three **modes**. Switch with `/mode`, or click the mode in the header:

| Mode | Who answers |
|---|---|
| **manager** (default) | Only the manager. Short questions get a quick answer from it; real work gets planned, delegated, reviewed and summed up, with staff results folded away. |
| **equal** | No boss: every seat answers on its own, and you read all the answers side by side. |
| **council** | Every seat posts its strategy, they vote on the best one (not their own), then all of them do the work following the winner, as in equal mode. You see every opinion and every vote. |

**Chat with one AI** in any mode: `@claude …`, `@gpt …`, `@gemini …`. It answers you directly, conversationally, with no manager in between. `@claude @gpt …` asks several at once, and naming one mid-sentence works too ("what do you think, @gpt?").

**Attach files** by dragging them into the prompt or typing `@path/to/file`. **Paste a picture** with **Ctrl+V**: a screenshot (Cmd+Ctrl+Shift+4) or a copied image shows up as `[image 1]` and goes with your message. Claude, GPT, Gemini and Ollama vision models (gemma4) see it directly; models that can't see images say so. PDFs, Word/RTF/HTML, text and images all work. Small files go into the prompt; long ones are saved as text and agents read them with their own tools, so the manager isn't sent the whole document.

**Talk to it** ("Jarvis" mode). Press **Ctrl+T** (or click the microphone at the left of the prompt) and speak. A golden wireframe orb opens over the office and pulses with your voice; it stays while the office works and while it reads the answer aloud, then fades (any key closes it, `/voice orb off` turns it off). Your words appear in the prompt as you talk; pause and it sends (Ctrl+T again sends at once, Esc cancels). The answer is read aloud in a British butler voice (macOS's Daniel), minus code, tables and links. With `/voice wake on` the mic stays open and you can just say **"Jarvis, …"**, or "Jarvis" and then your request; "at GPT, …" becomes `@gpt`. Esc (or "Jarvis, stop") hushes a reply mid-sentence.

**Talk over it.** While it answers a spoken request, you can just start talking: it stops reading and listens (it ignores its own voice coming back through the mic). For a few seconds after it finishes, the mic stays open, so you can reply without pressing anything ("thanks" or "never mind" ends it). If your sentence got cut off, keep talking: what you add within a few seconds is joined to it and asked again. It waits 2 s of quiet before sending; `/voice pause 3` gives you longer. `/voice followup off` turns talk-over off.

**Short spoken answers.** When you speak, the AIs are asked for one to three conversational sentences, with no lists or code. Say "explain…", "in detail", "walk me through…" or "step by step" and you get the full answer, read aloud in full. Typed requests are unchanged.

Speech becomes text **on your Mac**, with Apple's on-device speech model (`bin/listen`, built from `tools/listen.swift` the first time you talk). Only the text goes to the AIs, exactly as if you'd typed it. The listener is told your vault's note names and the AIs' names (on your Mac), so it writes "GRE Plan" rather than "grey plan"; near-misses of multi-word note names are snapped to the right spelling. The first time, run `/voice setup` to let macOS download the English model, and allow your terminal to use the microphone when macOS asks. `/voice` shows the settings: replies `on` (only to spoken requests, the default), `always` or `off`; `/voice voice Serena` to change the voice; `/voice voices` lists them.

**Your vault in the office.** The orb is your Obsidian vault: every note is a node and every `[[link]]` a filament, and the notes a request uses light up with their names (private notes stay nameless). Type `[[` in the prompt to pick a note; it goes along with your message. Asking about "my notes" or "my vault" brings the best-matching notes automatically. Private notes can be attached too, but then only local seats answer. `/vault` shows what's in it, `/vault search …` finds notes (on your Mac), `/vault open …` opens one in Obsidian, and `/vault orb` just shows the orb.

Text you select in the prompt box goes on the clipboard right away, because iTerm keeps Cmd+C for itself and never passes it to the app. Elsewhere, Option-drag selects as usual.

Keys: **↑↓** earlier prompts · **Ctrl+T** talk · **Ctrl+V** paste a picture or text · **Ctrl+G** write a long prompt in `$EDITOR` · **Ctrl+Y** copy the last answer · **Esc** stop · **Ctrl+E** save minutes and quit · **Ctrl+Q** quit · **Ctrl+B** side panel · **Ctrl+L** clear the feed. Long runs end with a macOS notification.

| Command | Does |
|---|---|
| `/help [cmd]` | what the app does, how to use it, every command |
| `/mode [manager\|equal\|council]` | who answers (saved; also a click on the mode in the header) |
| `/usage [session\|today\|all]` | calls, time and tokens per agent, and how much of each subscription limit is left |
| `/voice [setup\|wake on\|off\|replies …\|voice NAME\|test]` | talk to the office and hear it answer (above) |
| `/vault [search\|open\|orb]` | your Obsidian vault; `[[Note]]` in a message attaches one |
| `/copy [N\|code\|all]` | copy the last answer, the Nth, the newest file, or the whole session |
| `/sessions`, `/resume N` | earlier conversations; pick one up again, manager memory included |
| `/doctor` | check every CLI, login and setting |
| `/agents`, `/ping [agent…]` | who's installed; a tiny test call |
| `/tasks [all]` | what the manager delegated and each task's status |
| `/brief [save]`, `/minutes` | the briefing a new agent would read; meeting minutes to the vault |
| `/rounds [N]`, `/manager [agent]` | worker-round cap; who sits in the manager seat |
| `/model [agent] [model]`, `/models [check]` | an agent's model (also the picker on each card); test all options |
| `/privacy [on\|off\|refresh]`, `/outputs` | privacy tiers; files the agents produced |
| `/staff [add\|remove …]` | add or remove seats (also the ＋ under the cards) |
| `/cd [folder]` | the project the agents work in |
| `/write [on\|off]`, `/diff`, `/apply`, `/reject` | write mode (below) |
| `/test [cmd]`, `/review [agent…] [ref]`, `/race <task>` | run tests; have another model review; best of 3 |
| `/clear`, `/end`, `/quit` | clear the feed · save minutes and quit · quit |

## Adding staff

**＋ add staff** at the bottom of the staff list opens a form. Each new seat gets its own card, model picker and `@name`, and the manager can delegate to it.

- **Ollama model**: anything you've pulled (`ollama pull qwen3`). Runs on your Mac, so it's a local seat.
- **OpenAI-compatible API**: presets for DeepSeek, OpenRouter, Groq, Mistral, LM Studio and Ollama's `/v1`, or type any base URL. Paste your key into the form. It goes to the **macOS Keychain** (`ai-office:<name>`) and never into a file, `state.json` or the repo. Remote APIs are cloud seats, so they never see private notes.
- **Any AI CLI**: a command that reads the prompt on stdin, or has `{prompt}` where it belongs (`llm -m mistral`, `ollama run qwen3`). Tick "runs on this Mac" only if it really does.

**Test** sends a one-word request before you add it. The same from the prompt:

```text
/staff                                          # who's on staff
/staff add ollama qwen qwen3:8b
/staff add api deepseek https://api.deepseek.com/v1 deepseek-chat --key-env DEEPSEEK_API_KEY
/staff add cli llm --local -- llm -m mistral
/staff remove qwen                              # also deletes its Keychain key
```

## Working on code

```text
/cd ~/code/myproject        # agents read this project; AGENTS.md / CLAUDE.md are given to all of them
/write on                   # agents may now edit, each in its own copy
fix the flaky date parser   # the manager picks who does it
/diff gpt                   # read the change
/apply gpt                  # put it in your working tree (not committed)
/review                     # a different model reviews your uncommitted changes
/race add a --json flag     # claude, gemini and gpt each try; the tests pick the winner
```

In write mode each agent works in its own **git worktree** (a private checkout of HEAD under `worktrees/`). Your files don't change until you `/apply`. If the project has a test command, the office runs it after every change, sends failures back to the agent to fix (up to 2 times), and reports pass or fail next to each diff. Tests run under macOS `sandbox-exec`: no internet (localhost is fine), and writes only inside the worktree and temp/cache folders.

A project can carry its own settings in `.office.toml`:

```toml
test = "pytest -q"
manager = "claude"
mode = "council"
write = true
notes = "Use type hints. Never touch migrations/."
link = [".venv"]           # ignored folders to symlink into worktrees so tests can run
[models]
claude = "sonnet"
```

## Scripts and other tools

```bash
office -p "what changed in the auth module?" --cwd ~/code/app
office -p - --json < question.txt          # JSON: answer, agent, files, changes, seconds
office -p "fix the failing test" --write --cwd ~/code/app   # leaves the change in a worktree
```

`office mcp` runs the office as an **MCP server**, so other tools can walk in: `office_briefing` (catch up on what you've been doing), `office_ask` (a team answer), `office_ask_agent`, and `office_review` (another model reviews a diff). Add it to Claude Code with:

```bash
claude mcp add ai-office -- ~/.local/bin/office mcp
```

Anything private is withheld from MCP callers, the same as from cloud agents.

## Only the manager writes to you

Worker results are folded in the feed (click to open), each with a live timer and what it is doing while it runs. Fenced code blocks of 10+ lines are saved to `outputs/session-N/` under the filename the agent gives, and the feed shows a pointer instead. If the manager repeats a worker's file, it's recognized and not saved twice.

## Privacy tiers

Agents are **cloud** (claude, gemini, gpt, fm on `pcc`, Ollama `-cloud` models) or **local** (fm on `system`, Ollama models that run on your Mac). Put ollama in the manager seat and you can ask the team about private notes: the local manager sees them, cloud workers still can't, and its answers stay marked private. Private notes are files listed in `PRIVATE_PATHS`, plus any note under `PRIVATE_SCAN_DIRS` with `private: true` or a `#private` tag (set both in `config_local.py`).

- Before every cloud call, the office checks whether the text shares 8 or more consecutive words with a private note. If it does, the call is blocked. Attached files are checked the same way.
- Messages containing private text are marked in the room, and cloud agents see `[private: withheld]` instead.
- Claude workers also get `Read(…)` deny rules, so their own file tools can't open private notes.
- `/privacy off` turns the guard off for one session.

## How it works

- `adapters.py`: one async wrapper per CLI with the same interface, `ask(prompt, context, progress=, cwd=, write=)`. Streams each CLI's events for live progress and for the subscription limits Claude and Antigravity report.
- `office.py`: the manager loop (plan → parallel workers → review → final, with a hard round cap), quick answers, equal and council modes, @-chats, write mode, race, review, resume, and `office -p`.
- `project.py`: projects and `.office.toml`, git worktrees, the sandboxed test runner.
- `attach.py`: files in prompts. `room.py`: SQLite log of messages, tasks, calls and sessions (`office.db`, never committed).
- `commands.py`: the command registry; both front ends send every typed line to `dispatch()`.
- `voice.py` + `tools/listen.swift`: voice mode. The Swift helper wraps Apple's SpeechAnalyzer (on-device) and prints JSON lines; `voice.py` builds it, runs it, spots the wake word and reads replies with `say`.
- `vault.py`: notes, links and search over your Obsidian vault. `orb.py`: the orb, drawn in braille dots from the vault's graph.
- `tui.py`: the Textual dashboard; `staff_ui.py`: the add-staff form. `mcp_server.py`: the MCP server. `privacy.py`: privacy tiers.
- Memory: `/end` writes meeting minutes to your Obsidian vault, and the next session loads the newest ones.

Claude calls run with `--strict-mcp-config` and a short custom system prompt. Without these, each headless call loads Claude Code's full system prompt and every MCP server you have configured, which measured roughly 85k tokens for a one-word reply.

## Tests

```bash
.venv/bin/python tests/test_office.py
```

Uses fake agents, a temporary database and throwaway git repos, and calls no AI CLI.

## House rules for agents

Agents critique essays but never rewrite essay prose. Agents are read-only except in write mode, where they edit only their own worktree. Edit `HOUSE_RULES` and `WRITE_RULES` in `config.py` to change these.
