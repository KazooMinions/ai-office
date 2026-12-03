"""Privacy tiers.

Agents are "cloud" (their text goes to Anthropic, Google or OpenAI) or "local" (on-device).
Private notes are:
  - files listed in config.PRIVATE_PATHS (globs allowed), and
  - any .md under config.PRIVATE_SCAN_DIRS whose frontmatter has `private: true`
    or a `private` tag.

Two guards:
  1. Outbound check: before any cloud call, the office looks for any 8 consecutive words of a
     private note in the text it is about to send. If it finds any, the call is blocked. This covers everything the
     office itself sends (tasks, context, transcript, briefings).
  2. Claude workers also get deny rules (Read(//path)) so their own file tools can't open
     private notes. The other cloud CLIs have no per-file deny, so the outbound check and the
     workspace setting are what protect those.
"""
import re
from pathlib import Path

import config

SHINGLE = 8            # this many consecutive words shared with a private note counts as a leak


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9$€£%.,'-]+", text.lower())


def _shingles(text: str) -> set[tuple]:
    w = _words(text)
    return {tuple(w[i:i + SHINGLE]) for i in range(len(w) - SHINGLE + 1)}


def _is_private_note(path: Path) -> bool:
    try:
        head = path.read_text(encoding="utf-8", errors="ignore")[:600]
    except OSError:
        return False
    if not head.startswith("---"):
        return False
    front = head.split("---", 2)[1] if head.count("---") >= 2 else ""
    return bool(re.search(r"^private:\s*true\s*$", front, re.M | re.I)
                or re.search(r"^tags:.*\bprivate\b", front, re.M | re.I))


class Privacy:
    def __init__(self):
        self.enabled = True
        self.blocked = 0
        self._index: dict[str, str] | None = None
        self._files: list[Path] | None = None

    def files(self) -> list[Path]:
        if self._files is None:
            found: set[Path] = set()
            for pattern in config.PRIVATE_PATHS:
                p = Path(pattern).expanduser()
                found.update(x for x in p.parent.glob(p.name) if x.is_file())
            for d in config.PRIVATE_SCAN_DIRS:
                d = Path(d).expanduser()
                if d.is_dir():
                    found.update(x for x in d.rglob("*.md")
                                 if ".obsidian" not in x.parts and _is_private_note(x))
            self._files = sorted(found)
        return self._files

    def refresh(self):
        self._files = self._index = None

    def _lines(self) -> dict[tuple, str]:
        if self._index is None:
            self._index = {}
            for f in self.files():
                try:
                    body = f.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                if body.startswith("---") and body.count("---") >= 2:
                    body = body.split("---", 2)[2]          # skip frontmatter
                for sh in _shingles(body):
                    self._index[sh] = f.name
        return self._index

    def leaks(self, text: str) -> set[str]:
        """Names of private notes that share 8+ consecutive words with text."""
        idx = self._lines()
        if not idx:
            return set()
        return {idx[sh] for sh in _shingles(text) if sh in idx}

    def check(self, agent, text: str) -> str | None:
        """Error message if sending text to agent would leak private notes, else None."""
        if not self.enabled or getattr(agent, "tier", "cloud") == "local":
            return None
        hits = self.leaks(text)
        if not hits:
            return None
        self.blocked += 1
        return (f"blocked by privacy: this would send text from {', '.join(sorted(hits))} (private) "
                f"to a cloud model. Use @fm (on-device), or /privacy off for this session.")

    def deny_rules(self) -> list[str]:
        """Claude Code permission rules that stop its file tools reading private notes."""
        return [f"Read(/{f})" for f in self.files()]    # //abs/path = absolute in Claude rules
