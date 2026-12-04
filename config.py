"""Settings for AI Office. Edit these, not the code.

Personal settings (your vault path, workspace) go in config_local.py, which git ignores.
Copy config_local.example.py to start. Anything set there overrides this file.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "office.db"
STATE_PATH = ROOT / "state.json"          # manager seat + model choices (not committed)
OUTPUTS_DIR = ROOT / "outputs"            # code and files the agents produce (not committed)
OUTPUT_MIN_LINES = 10                     # fenced blocks this long are saved as files

# Workers run here. Every agent is read-only, so they can read files in this
# folder but never change them. Point it at a project to let them read it.
WORKSPACE = Path.home() / "Documents"

# The office's folder in your Obsidian vault: minutes, Briefing.md. The newest minutes are
# loaded at the start of the next session. Set your real path in config_local.py.
VAULT_DIR = Path.home() / "Documents" / "Vault" / "AI Office"
MINUTES_TO_LOAD = 2

# Antigravity CLI --mode for the gemini worker. None = its default mode, which answers
# normally and refuses tool calls that need approval. ("plan" writes plans instead of
# answering, and "auto" isn't available on personal accounts.)
GEMINI_MODE = None

# Privacy: notes that may only go to local (on-device) agents. See privacy.py.
PRIVATE_PATHS: list = []                  # files or globs, e.g. "~/Notes/Money.md"
PRIVATE_SCAN_DIRS: list = []              # folders to scan for `private: true` / #private notes

# Context window per agent, for the dashboard's context meter (approximate).
CONTEXT_WINDOWS = {"claude": 200_000, "gemini": 1_000_000, "gpt": 400_000, "fm": 4_096, "ollama": 32_768}

# Ollama (local open models). The seat talks to Ollama's own server on this Mac.
OLLAMA_URL = "127.0.0.1:11434"
OLLAMA_MODEL = None         # None = prefer gemma, else the first installed chat model
OLLAMA_NUM_CTX = 32_768     # context the office asks Ollama for (more needs more memory)

MAX_ROUNDS = 3             # hard cap on worker rounds per prompt
MODE = "manager"           # manager: only the manager answers (it may delegate behind the scenes)
                           # equal: every seat answers on its own · council: opinions, a vote, then equal
QUICK_MAX_CHARS = 280      # manager mode: longer prompts always go to the team
FIX_ATTEMPTS = 2           # write mode: times a worker is sent back to fix failing tests
TEST_TIMEOUT_S = 300
TEST_SANDBOX = True        # run test commands under macOS sandbox-exec: no network,
                           # writes only inside the worktree and temp/cache folders
NOTIFY_AFTER_S = 20        # dashboard: macOS notification when a run takes at least this long
CLIPBOARD_CMD = ["pbcopy"]
INLINE_ATTACH_CHARS = 6000 # attached files up to this size go into the prompt; bigger ones are
                           # saved as text and agents read them with their file tools
WORKTREES_DIR = ROOT / "worktrees"        # write mode: one git worktree per agent (not committed)
LINK_INTO_WORKTREES = [".venv", "venv", "node_modules"]   # symlinked so tests can run
WORKER_TIMEOUT_S = 600      # one CLI call
MANAGER_TIMEOUT_S = 300
TRANSCRIPT_CHARS = 12_000   # how much room history a direct @mention sees

# What the manager is told about each worker. Keys must match adapters.AGENTS.
STRENGTHS = {
    "claude": "careful reasoning, writing critique, code review, nuanced judgment. "
              "Expensive: give it summaries, not long documents.",
    "gemini": "very large context window: reading long documents, whole folders or the "
              "vault, then summarizing them; broad research and brainstorming.",
    "gpt":    "coding and debugging, step-by-step problem solving, math, "
              "a second opinion that differs from Claude's.",
    "ollama": "a local open model (Ollama, e.g. Gemma) running on this Mac: private, free, no usage "
              "limits; may see private notes; ~32k context. Fine for summaries, drafts and simple code, "
              "weaker than the cloud models at hard reasoning. No file tools: give it the text. "
              "Sees attached pictures when its model has vision (gemma4 does).",
    "fm":     "Apple's on-device model: runs locally, so it is the ONLY agent allowed to handle "
              "private notes. Small and fast; tiny context (~4k tokens), weak at reasoning and code. Can't see pictures.",
}

# Rules every agent gets, the manager included.
HOUSE_RULES = """\
House rules for everyone in this office:
- Agents critique essays; they never rewrite essay prose. Point at sentences, say what is weak
  and why, ask questions. Never supply replacement sentences or paragraphs for an essay.
- You are read-only. Do not modify files.
- If you write code, give each file in ONE fenced block with its filename on the line just before
  it (e.g. `snake.py`). The office saves long blocks as files automatically.
- Be concise. Lead with the answer, then the reasoning."""

# Replaces the read-only rule and the code-block rule when an agent works in write mode.
WRITE_RULES = """\
House rules for everyone in this office:
- Agents critique essays; they never rewrite essay prose.
- WRITE MODE: your current folder is your own git worktree, a private copy of the project.
  Edit files there directly with your tools. Don't paste whole files into your reply.
- Stay inside this folder. Don't commit, push, install packages or touch anything outside it.
- If a test command is given, run it before you finish and make it pass. Never weaken or
  delete tests to make them pass.
- Finish with a short summary: what you changed, why, and anything left undone."""


try:                                    # personal overrides, never committed
    from config_local import *          # noqa: F401,F403
except ImportError:
    pass
