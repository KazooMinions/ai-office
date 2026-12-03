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
CONTEXT_WINDOWS = {"claude": 200_000, "gemini": 1_000_000, "gpt": 400_000, "fm": 4_096}

MAX_ROUNDS = 3             # hard cap on worker rounds per prompt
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
    "fm":     "Apple's on-device model: runs locally, so it is the ONLY agent allowed to handle "
              "private notes. Small and fast; tiny context (~4k tokens), weak at reasoning and code.",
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


try:                                    # personal overrides, never committed
    from config_local import *          # noqa: F401,F403
except ImportError:
    pass
