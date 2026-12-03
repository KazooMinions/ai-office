"""Settings for AI Office. Edit these, not the code.

Personal settings (your vault path, workspace) go in config_local.py, which git ignores.
Copy config_local.example.py to start. Anything set there overrides this file.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "office.db"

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
}

# Rules every agent gets, the manager included.
HOUSE_RULES = """\
House rules for everyone in this office:
- Agents critique essays; they never rewrite essay prose. Point at sentences, say what is weak
  and why, ask questions. Never supply replacement sentences or paragraphs for an essay.
- You are read-only. Do not modify files.
- Be concise. Lead with the answer, then the reasoning."""


try:                                    # personal overrides, never committed
    from config_local import *          # noqa: F401,F403
except ImportError:
    pass
