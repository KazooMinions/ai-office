"""Voice mode ("Jarvis"): talk to the office and it talks back.

Listening runs on this Mac: bin/listen (built from tools/listen.swift) uses Apple's on-device
speech model, so your voice never leaves the machine. Only the text it hears is sent, exactly as if
you'd typed it. Replies are read aloud with macOS `say`.

Two ways in:
  push to talk   Ctrl+T (or click the mic) and speak; it sends when you stop talking
  wake word      `/voice wake on`, then say "Jarvis, …" any time the dashboard is open
"""
import difflib
import json
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "tools" / "listen.swift"
HELPER = ROOT / "bin" / "listen"

WAKE = "jarvis"
# what the speech model sometimes writes when you say "Jarvis"
WAKE_SOUNDALIKES = {"jarvis": ["jarvis", "jarvis's", "jervis", "javis", "jarvys", "jarvas"]}
VOICE = "Daniel"          # en_GB; the closest built-in to a butler AI. /voice voice <name> changes it
RATE = 195                # words per minute
SPOKEN_LIMIT = 600        # characters read aloud per reply; the rest stays on screen
DETAIL_LIMIT = 2500       # …when you asked for an explanation
PAUSE = 2.0               # seconds of quiet that end what you're saying (/voice pause)
FOLLOW_UP = 8.0           # seconds after it answers when you can reply without Ctrl+T

# Spoken requests get short answers unless you ask for an explanation.
DETAIL = re.compile(
    r"\b(explain\w*|describe|walk me through|in detail|detailed|elaborate|teach me|tell me more|"
    r"tell me everything|go deeper|deep dive|break (it |this |that )?down|step by step|"
    r"long answer|full answer|in depth|thoroughly)\b", re.I)
BRIEF_NOTE = ("(Spoken request: your answer will be read aloud. Reply in one to three short, conversational "
              "sentences. No lists, headings, tables or code unless asked. If more detail would help, offer it "
              "in a few words at the end.)")
DETAIL_NOTE = ("(Spoken request: your answer will be read aloud. They asked for an explanation, so explain "
               "fully, in plain spoken language: short paragraphs, no tables, code only if it's essential.)")


def wants_detail(text: str) -> bool:
    return bool(DETAIL.search(text))


def style_note(text: str) -> str:
    """The instruction that goes with a spoken request (the user never sees it)."""
    return DETAIL_NOTE if wants_detail(text) else BRIEF_NOTE


def is_echo(heard: str, spoken: list[str]) -> bool:
    """Did the mic just pick up the office's own voice? True when most of the heard words are
    words it was saying a moment ago."""
    words = re.findall(r"[a-z0-9']+", heard.lower())
    if not words or not spoken:
        return False
    pool = set(re.findall(r"[a-z0-9']+", " ".join(spoken).lower()))
    return sum(w in pool for w in words) / len(words) >= 0.6


# ---- the listening helper ----
def build() -> str | None:
    """Compile bin/listen if it's missing or older than its source. Returns an error, or None."""
    if HELPER.exists() and HELPER.stat().st_mtime >= SOURCE.stat().st_mtime:
        return None
    swiftc = shutil.which("swiftc")
    if not swiftc:
        return "Voice needs the Swift compiler: run `xcode-select --install` once."
    HELPER.parent.mkdir(exist_ok=True)
    r = subprocess.run([swiftc, "-O", "-parse-as-library", str(SOURCE), "-o", str(HELPER)],
                       capture_output=True, text=True, timeout=600)
    if r.returncode:
        err = [ln for ln in r.stderr.splitlines() if "error:" in ln]
        return "Couldn't build the voice helper: " + ("; ".join(err[:3]) or r.stderr[-300:])
    return None


def check(locale: str = "en-US") -> dict:
    """{"model": installed|not-installed|downloading|unsupported, "mic": allowed|ask|denied, ...}"""
    if err := build():
        return {"error": err}
    r = subprocess.run([str(HELPER), "--check", "--locale", locale], capture_output=True, text=True, timeout=60)
    return _last_json(r.stdout) or {"error": r.stderr.strip() or "the voice helper didn't answer"}


def install_model(locale: str = "en-US") -> dict:
    """Ask macOS to download its speech model for the locale (Apple's own asset, kept by the system)."""
    if err := build():
        return {"error": err}
    r = subprocess.run([str(HELPER), "--install", "--locale", locale], capture_output=True, text=True,
                       timeout=1800)
    return _last_json(r.stdout) or {"error": r.stderr.strip() or "install failed"}


def transcribe_file(path: str, locale: str = "en-US", hints: list[str] | None = None) -> str:
    """Transcribe a recording (used by the tests)."""
    if err := build():
        raise RuntimeError(err)
    args = [str(HELPER), "--file", path, "--locale", locale]
    tmp = None
    if hints:
        tmp = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False)
        tmp.write("\n".join(hints))
        tmp.close()
        args += ["--hints", tmp.name]
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=300)
    finally:
        if tmp:
            Path(tmp.name).unlink(missing_ok=True)
    last = _last_json(r.stdout) or {}
    if last.get("type") != "final":
        raise RuntimeError(last.get("message") or last.get("type") or r.stderr.strip() or "no transcript")
    return last["text"]


def _last_json(out: str) -> dict | None:
    for line in reversed(out.strip().splitlines()):
        try:
            return json.loads(line)
        except ValueError:
            continue
    return None


SAY_AS = {"gpt": "GPT", "fm": "FM"}


def hints(note_names: list[str], agent_names: list[str]) -> list[str]:
    """Words the listener should expect: the wake word, the AIs' names, your vault's note names and
    the distinctive words in them ("GRE Plan", "GRE", "Lagrange"). They stay on this Mac."""
    out = [WAKE.capitalize()] + [SAY_AS.get(a, a.capitalize()) for a in agent_names]
    for name in note_names:
        clean = re.sub(r"^\d+\s+", "", name).strip()        # "00 Home" → "Home"
        if clean:
            out.append(clean)
        for word in re.findall(r"[A-Za-z][A-Za-z'&-]+", clean):
            if word.isupper() or (len(word) >= 5 and word[0].isupper()):
                out.append(word)
    seen, unique = set(), []
    for h in out:
        if h.lower() not in seen:
            seen.add(h.lower())
            unique.append(h)
    return unique[:300]


def fix_names(text: str, names: list[str], cutoff: float = 0.8) -> str:
    """Snap near-misses onto note names of two words or more: "the grey plan" → "the GRE Plan".
    Single words are left alone (too easy to get wrong)."""
    words = text.split()
    for name in sorted(names, key=len, reverse=True):
        target = re.sub(r"^\d+\s+", "", name).replace("&", "and")
        n = len(target.split())
        if n < 2 or len(words) < n:
            continue
        want = target.lower()
        i = 0
        while i + n <= len(words):
            window = words[i:i + n]
            core = " ".join(window).strip(".,!?;:").lower().replace("&", "and")
            proper = re.sub(r"^\d+\s+", "", name)
            inner_pause = any(re.search(r"[.,!?;:]$", w) for w in window[:-1])
            if not inner_pause and " ".join(window).rstrip(".,!?;:") != proper and core[:1] == want[:1] \
                    and difflib.SequenceMatcher(None, core, want).ratio() >= cutoff:
                tail = re.search(r"[.,!?;:]*$", window[-1]).group()
                words[i:i + n] = (proper + tail).split()
                i += len(name.split())
            else:
                i += 1
    return " ".join(words)


class Listener:
    """One run of bin/listen. on_event(dict) is called from a background thread for every line
    it prints, then once with {"type": "exit", "code": n} when it ends."""

    def __init__(self, on_event, continuous: bool = False, locale: str = "en-US", hints: list[str] | None = None,
                 pause: float = PAUSE):
        self.on_event, self.continuous, self.locale, self.hints = on_event, continuous, locale, hints or []
        self.pause = pause
        self.cancelled = False
        self.proc: subprocess.Popen | None = None

    def start(self) -> str | None:
        if err := build():
            return err
        if self.cancelled:
            return None
        args = [str(HELPER), "--continuous" if self.continuous else "--once", "--locale", self.locale,
                "--silence", str(self.pause)]
        if self.hints:
            f = tempfile.NamedTemporaryFile("w", prefix="office-hints-", suffix=".txt", delete=False)
            f.write("\n".join(self.hints))
            f.close()
            args += ["--hints", f.name]
        self.proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True, bufsize=1)
        threading.Thread(target=self._read, args=(self.proc,), daemon=True).start()
        if self.cancelled:                    # cancelled while it was starting
            self.proc.terminate()
        return None

    def _read(self, proc):
        for line in proc.stdout:
            try:
                self.on_event(json.loads(line))
            except ValueError:
                continue
        self.on_event({"type": "exit", "code": proc.wait()})

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def finish(self):
        """Stop listening but keep (and send) what was heard."""
        if self.running:
            try:
                self.proc.stdin.write("stop\n")
                self.proc.stdin.flush()
                self.proc.stdin.close()
            except OSError:
                pass

    def cancel(self):
        """Stop listening and drop it."""
        self.cancelled = True
        if self.running:
            self.proc.terminate()


# ---- wake word ----
def after_wake(text: str, word: str = WAKE) -> str | None:
    """The request after the wake word, "" if the wake word came alone, None if it wasn't said.
    "Hey Jarvis, what's the weather" → "what's the weather"."""
    names = WAKE_SOUNDALIKES.get(word.lower(), [word.lower()])
    alt = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    m = re.search(rf"\b(?:{alt})\b[\s,.!?:;—-]*", text, re.I)
    if not m:
        return None
    return text[m.end():].strip()


# ---- speaking ----
def speakable(text: str, limit: int = SPOKEN_LIMIT) -> str:
    """Markdown reply → something worth hearing: no code, links, tables or symbols, and short."""
    t = re.sub(r"```.*?(```|$)", "\nThe code is on screen.\n", text, flags=re.S)
    t = re.sub(r"^\s*\|.*\|\s*$", " ", t, flags=re.M)                 # table rows
    t = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", t)                   # [label](url) → label
    t = re.sub(r"https?://\S+", "a link", t)
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = re.sub(r"^\s{0,3}#{1,6}\s*", "", t, flags=re.M)               # headings
    t = re.sub(r"^\s*(?:[-*+•]|\d+[.)])\s+", "", t, flags=re.M)       # bullets
    t = re.sub(r"[*_~]{1,3}([^*_~\n]+)[*_~]{1,3}", r"\1", t)           # bold / italic
    t = re.sub(r"(The code is on screen\.\s*)+", "The code is on screen.\n", t)
    t = re.sub(r"[ \t]*\n+[ \t]*", ". ", t.strip())
    t = re.sub(r"\.(\s*\.)+", ".", t)
    t = re.sub(r"([!?:;])\.", r"\1", t)
    t = re.sub(r"\s{2,}", " ", t).strip(" .")
    if not t:
        return ""
    if len(t) <= limit:
        return t + "."  if t[-1] not in ".!?" else t
    cut = t[:limit]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    cut = cut[:end + 1] if end > limit // 3 else cut.rsplit(" ", 1)[0] + "…"
    return cut + " The rest is on screen."


def voices() -> list[str]:
    try:
        out = subprocess.run(["say", "-v", "?"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    names = []
    for ln in out.splitlines():
        m = re.match(r"(.+?)\s+[a-z]{2,3}_[A-Za-z0-9]+\s*(#|$)", ln.strip())
        if m and m.group(1) not in names:
            names.append(m.group(1))
    return names


def has_voice(name: str) -> bool:
    """"Daniel" matches "Daniel" and "Daniel (English (UK))"."""
    name = name.lower()
    return any(v.lower() == name or v.lower().split(" (")[0] == name for v in voices())


class Speaker:
    """Reads replies aloud one after another with `say`. stop() hushes it at once."""

    def __init__(self, voice: str = VOICE, rate: int = RATE):
        self.voice, self.rate = voice, rate
        self.queue: list[str] = []
        self.current = ""                     # what it's saying now (the orb's caption)
        self.said: list[tuple[float, str]] = []   # (when it finished, text): for echo checks
        self.proc: subprocess.Popen | None = None
        self.lock = threading.Lock()
        self.available = bool(shutil.which("say"))

    def say(self, text: str):
        text = text.strip()
        if not text or not self.available:
            return
        with self.lock:
            self.queue.append(text)
            if not self._busy():
                self._next()

    def _busy(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def _next(self):
        if not self.queue:
            self.proc = None
            return
        text = self.queue.pop(0)
        self.current = text
        cmd = ["say", "-r", str(self.rate)] + (["-v", self.voice] if self.voice else [])
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, text=True)
        try:
            self.proc.stdin.write(text)       # via stdin, so text starting with "-" is safe
            self.proc.stdin.close()
        except OSError:
            pass
        threading.Thread(target=self._wait, args=(self.proc,), daemon=True).start()

    def _wait(self, proc):
        proc.wait()
        with self.lock:
            self.said = [x for x in self.said if time.time() - x[0] < 10] + [(time.time(), self.current)]
            if self.proc is proc:
                self._next()

    def recent(self, seconds: float = 4.0) -> list[str]:
        """What it's saying now and what it finished saying in the last few seconds."""
        now = time.time()
        out = [t for when, t in self.said if now - when < seconds]
        if self.speaking:
            out.append(self.current)
        return out

    @property
    def speaking(self) -> bool:
        return self._busy() or bool(self.queue)

    def stop(self):
        with self.lock:
            self.queue.clear()
            if self._busy():
                self.said.append((time.time(), self.current))     # its echo may still be in the room
                self.proc.terminate()
            self.proc = None
