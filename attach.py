"""Attachments: files mentioned in a prompt.

    summarize @notes/plan.md          @path (relative to the project, or ~/…, or absolute)
    what's wrong in /Users/me/a.pdf   a full path, which is what dragging a file into iTerm types

Text is pulled out of each file (PDF with pypdf, Word/RTF/HTML with macOS textutil, images
kept as images). Small files go into the prompt. Bigger ones are saved as .txt next to the
session's outputs, and the prompt says where, so agents read them with their own file tools
instead of every agent (and the manager) getting the whole thing. fm has no file tools, so
it gets the text inline, trimmed.
"""
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import config

IMAGES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".tiff", ".tif", ".bmp"}
NATIVE = {".png", ".jpg", ".jpeg"}      # what every vision model reads; others are converted with sips
TEXTUTIL = {".docx", ".doc", ".rtf", ".rtfd", ".odt", ".html", ".htm", ".webarchive"}
MAX_TEXT_BYTES = 5_000_000
PREVIEW = 600
FULL_CHARS = 60_000           # ~15k tokens: fits Ollama's 32k context with room to answer

# @"path with spaces" | @path | 'quoted /path' | "quoted /path" | /path\ with\ escapes | ~/path
TOKEN = re.compile(r"""@"([^"]+)"|@((?:\\ |[^\s])+)|'(/[^']+|~/[^']+)'|"(/[^"]+|~/[^"]+)"|"""
                   r"""(?<![\w@])((?:/|~/)(?:\\ |[^\s])+)""")


@dataclass
class Attachment:
    path: Path
    kind: str                 # text | image | unreadable
    text: str = ""
    saved: Path | None = None  # where the extracted text (or image copy) lives for agents

    @property
    def label(self) -> str:
        if self.kind == "text":
            return f"{self.path.name} ({len(self.text):,} chars)"
        return f"{self.path.name} ({self.kind})"


@dataclass
class Attached:
    prompt: str                       # what agents with file tools get (big files by reference)
    inline: str                       # what fm gets (text inline, trimmed to its tiny context)
    full: str = ""                    # what Ollama gets (text inline, up to FULL_CHARS per file)
    files: list = field(default_factory=list)
    private: set = field(default_factory=set)   # private notes the attachments quote
    dirs: list = field(default_factory=list)    # folders agents need read access to

    @property
    def images(self) -> list[Path]:
        """Attached pictures (PNG/JPEG copies), for models that take images directly."""
        return [a.saved for a in self.files if a.kind == "image" and a.saved]


def _resolve(raw: str, base: Path) -> Path | None:
    raw = raw.replace("\\ ", " ").rstrip(".,;:!?)")
    p = Path(raw).expanduser()
    for cand in ([p] if p.is_absolute() else [base / p, Path.home() / p]):
        if cand.is_file():
            return cand.resolve()
    return None


def find(text: str, base: Path) -> list[Path]:
    out = []
    for m in TOKEN.finditer(text):
        raw = next(g for g in m.groups() if g)
        p = _resolve(raw, base)
        if p and p not in out:
            out.append(p)
    return out


def extract(path: Path) -> tuple[str, str]:
    ext = path.suffix.lower()
    if ext in IMAGES:
        return "image", ""
    try:
        if ext == ".pdf":
            from pypdf import PdfReader
            return "text", "\n\n".join((pg.extract_text() or "") for pg in PdfReader(str(path)).pages)
        if ext in TEXTUTIL and shutil.which("textutil"):
            r = subprocess.run(["textutil", "-convert", "txt", "-stdout", str(path)],
                               capture_output=True, text=True, timeout=60)
            if r.returncode == 0:
                return "text", r.stdout
        if path.stat().st_size <= MAX_TEXT_BYTES:
            data = path.read_bytes()
            if b"\x00" not in data[:8192]:
                return "text", data.decode("utf-8", errors="replace")
    except Exception as e:                       # bad PDF, missing pypdf…
        return "unreadable", str(e)[:200]
    return "unreadable", "binary file"


def expand(prompt: str, paths: list[Path], folder: Path, privacy=None) -> Attached:
    """Build the prompt with attachments. folder: where extracted text is saved."""
    if not paths:
        return Attached(prompt, prompt, prompt)
    folder.mkdir(parents=True, exist_ok=True)
    ref, inline, full, files, private = [], [], [], [], set()
    for p in paths:
        kind, text = extract(p)
        a = Attachment(p, kind, text if kind == "text" else "")
        files.append(a)
        if kind == "text":
            if privacy is not None:
                private |= privacy.leaks(text)
            if len(text) <= config.INLINE_ATTACH_CHARS:
                block = f"### {p.name}\n```\n{text}\n```"
                ref.append(block)
            else:
                a.saved = folder / f"{p.stem}.txt"
                a.saved.write_text(text, encoding="utf-8")
                ref.append(f"### {p.name} ({len(text):,} characters: too long to paste)\n"
                           f"Full text saved at `{a.saved}`. Read it with your file tools.\n"
                           f"Starts:\n> " + " ".join(text[:PREVIEW].split()) + " …")
            inline.append(f"### {p.name}\n{text[:config.INLINE_ATTACH_CHARS]}")
            cut = "\n…(cut)" if len(text) > FULL_CHARS else ""
            full.append(f"### {p.name}\n{text[:FULL_CHARS]}{cut}")
        elif kind == "image":
            a.saved = _image_copy(p, folder)
            ref.append(f"### {p.name} (image)\nSaved at `{a.saved}`. Open it with your file tools (Read) to "
                       f"see it. The picture is also given directly to every worker: claude, gpt, gemini "
                       f"and ollama (vision models such as gemma4) can see it; fm can't.")
            inline.append(f"### {p.name}\n(an image; fm can't see images)")
            full.append(f"### {p.name}\n(an image at {a.saved})")
        else:
            ref.append(f"### {p.name}\n(couldn't read this file: {text})")
            inline.append(ref[-1])
            full.append(ref[-1])
    head = "\n\n## Attached files\n"
    return Attached(prompt + head + "\n\n".join(ref), prompt + head + "\n\n".join(inline),
                    prompt + head + "\n\n".join(full), files, private, [folder])


def _image_copy(p: Path, folder: Path) -> Path:
    """A PNG/JPEG copy of an image in the attachments folder (HEIC, TIFF… are converted)."""
    if p.suffix.lower() in NATIVE:
        dest = folder / p.name
        if dest != p:
            shutil.copy2(p, dest)
        return dest
    dest = folder / f"{p.stem}.png"
    r = subprocess.run(["sips", "-s", "format", "png", str(p), "--out", str(dest)],
                       capture_output=True, timeout=60) if shutil.which("sips") else None
    if r is None or r.returncode or not dest.exists():
        dest = folder / p.name
        shutil.copy2(p, dest)
    return dest


_PNG_FROM_CLIPBOARD = """
set f to open for access POSIX file "{dest}" with write permission
set eof f to 0
write (the clipboard as «class PNGf») to f
close access f
"""


def clipboard_file(folder: Path) -> Path | None:
    """What's on the macOS clipboard, as a file to attach: a screenshot or copied picture is
    saved as PNG in folder; a file copied in Finder is returned as is. None if it's just text."""
    def osa(script: str) -> str:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else ""
    if not shutil.which("osascript"):
        return None
    info = osa("clipboard info")
    if "furl" in info:
        p = Path(osa("POSIX path of (the clipboard as «class furl»)"))
        if p.is_file():
            return p
    if any(k in info for k in ("PNGf", "TIFF", "JPEG", "GIFf", "8BPS", "public.png")):
        folder.mkdir(parents=True, exist_ok=True)
        n = 1 + sum(1 for _ in folder.glob("pasted-*.png"))
        dest = folder / f"pasted-{n}.png"
        osa(_PNG_FROM_CLIPBOARD.format(dest=str(dest).replace('"', '\\"')))
        if dest.exists() and dest.stat().st_size > 0:
            return dest
    return None
