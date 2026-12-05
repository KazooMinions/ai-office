"""Your Obsidian vault inside the office.

  [[Note name]] in a message attaches that note (typing [[ opens a picker)
  "…my notes / my vault…" attaches the notes that best match the request
  /vault                  what's in it: notes, links, hubs
  /vault search words     find notes (searched on this Mac)
  /vault open Note        open it in Obsidian
  /vault orb              the vault as a golden orb (also shown while you talk to Jarvis)

Private notes (privacy.py) can be attached, but then only local seats may answer, exactly as
for any other private text. Their contents are never shown in search results.
The vault is the folder above config.VAULT_DIR (the office's own folder in it), or VAULT_ROOT.
"""
import re
import subprocess
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

import config

LINK = re.compile(r"\[\[([^\[\]|#^]+)(?:[#^][^\[\]|]*)?(?:\|[^\[\]]*)?\]\]")
ASKS_VAULT = re.compile(r"\b(my|the) (vault|notes|second brain|obsidian)\b", re.I)
STOP = set("""a an and are as at be but by can do does for from has have how i if in into is it its
me my of on or our so that the their them then there these this to was we what when where which who
why will with you your vault notes note about tell show find check look say said please jarvis""".split())


@dataclass
class Note:
    name: str
    path: Path
    links: list[str] = field(default_factory=list)
    private: bool = False
    text: str = ""


def root() -> Path | None:
    r = getattr(config, "VAULT_ROOT", None) or config.VAULT_DIR.parent
    r = Path(r).expanduser()
    return r if r.is_dir() else None


_cache: dict = {"at": 0.0, "root": None, "notes": []}


def notes(privacy=None) -> list[Note]:
    """Every .md note (not .obsidian, not the office's own minutes), read at most every 30 s."""
    r = root()
    if r is None:
        return []
    if _cache["root"] == r and time.time() - _cache["at"] < 30:
        return _cache["notes"]
    private = set()
    if privacy is not None:
        private = {p.resolve() for p in privacy.files()}
    out = []
    office_dir = config.VAULT_DIR.resolve()
    for p in sorted(r.rglob("*.md")):
        if ".obsidian" in p.parts or ".trash" in p.parts or office_dir in p.resolve().parents:
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        links = []
        for m in LINK.finditer(text):
            name = m.group(1).strip().rsplit("/", 1)[-1]
            if name and name not in links:
                links.append(name)
        out.append(Note(p.stem, p, links, p.resolve() in private or _flagged(text), text))
    _cache.update(at=time.time(), root=r, notes=out)
    return out


def _flagged(text: str) -> bool:
    if not text.startswith("---"):
        return False
    front = text.split("---", 2)[1] if text.count("---") >= 2 else ""
    return bool(re.search(r"^private:\s*true\s*$", front, re.M | re.I)
                or re.search(r"^tags:.*\bprivate\b", front, re.M | re.I))


def find(name: str, privacy=None) -> Note | None:
    name = name.strip().removesuffix(".md").lower()
    all_ = notes(privacy)
    return (next((n for n in all_ if n.name.lower() == name), None)
            or next((n for n in all_ if n.name.lower().startswith(name)), None) if name else None)


def complete(prefix: str, privacy=None, limit: int = 8) -> list[Note]:
    """Notes for the [[ picker: names starting with prefix first, then names containing it."""
    p = prefix.lower().strip()
    all_ = notes(privacy)
    first = [n for n in all_ if n.name.lower().startswith(p)]
    return (first + [n for n in all_ if p in n.name.lower() and n not in first])[:limit]


def linked(text: str, privacy=None) -> list[Note]:
    """Notes named with [[…]] in a message."""
    out = []
    for m in LINK.finditer(text):
        n = find(m.group(1), privacy)
        if n and n not in out:
            out.append(n)
    return out


def _terms(query: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9&'-]{2,}", query.lower()) if w not in STOP]


def search(query: str, privacy=None, limit: int = 5) -> list[tuple[Note, float]]:
    """Notes ranked by how well they match the words of query (title words count most)."""
    terms = _terms(query)
    if not terms:
        return []
    ranked = []
    for n in notes(privacy):
        title, body = n.name.lower(), n.text.lower()
        score = 0.0
        for t in terms:
            if t in title:
                score += 6
            hits = body.count(t)
            if hits:
                score += 1 + min(hits, 12) ** 0.5
        if score:
            ranked.append((n, score))
    ranked.sort(key=lambda x: -x[1])
    return ranked[:limit]


def snippet(note: Note, query: str, width: int = 110) -> str:
    if note.private:
        return "(private note: contents not shown)"
    body = note.text.split("---", 2)[2] if note.text.startswith("---") and note.text.count("---") >= 2 else note.text
    flat = " ".join(body.split())
    pos = min((p for t in _terms(query) if (p := flat.lower().find(t)) >= 0), default=0)
    start = max(0, pos - width // 3)
    s = flat[start:start + width]
    return ("…" if start else "") + s + ("…" if start + width < len(flat) else "")


def for_request(text: str, privacy=None) -> list[Note]:
    """The notes a message brings along: its [[links]], or, when it asks about "my notes" or
    "my vault" without naming one, the best matches for its words."""
    picked = linked(text, privacy)
    if not picked and ASKS_VAULT.search(text):
        found = search(text, privacy, limit=3)
        if found:
            best = found[0][1]
            picked = [n for n, s in found if s >= best * 0.4]
    return picked


def graph(privacy=None) -> tuple[list[str], list[tuple[int, int]], set[int]]:
    """(note names, undirected links between them, indexes of private notes) for the orb."""
    all_ = notes(privacy)
    index = {n.name.lower(): i for i, n in enumerate(all_)}
    edges = set()
    for i, n in enumerate(all_):
        for target in n.links:
            j = index.get(target.lower())
            if j is not None and j != i:
                edges.add((min(i, j), max(i, j)))
    return [n.name for n in all_], sorted(edges), {i for i, n in enumerate(all_) if n.private}


def stats(privacy=None) -> dict:
    all_ = notes(privacy)
    names, edges, private = graph(privacy)
    degree = {i: 0 for i in range(len(names))}
    for a, b in edges:
        degree[a] += 1
        degree[b] += 1
    hubs = sorted(degree, key=lambda i: -degree[i])[:5]
    return {"root": root(), "notes": len(all_), "links": len(edges), "private": len(private),
            "hubs": [(names[i], degree[i]) for i in hubs if degree[i]]}


def open_in_obsidian(note: Note) -> str:
    r = root()
    rel = note.path.relative_to(r).with_suffix("").as_posix()
    url = "obsidian://open?" + urllib.parse.urlencode({"vault": r.name, "file": rel}, quote_via=urllib.parse.quote)
    subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return url
