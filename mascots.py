"""Pixel mascots for the staff cards: original pixel art in each AI's spirit, not their logos.

Each mascot is a 6-pixel-tall bitmap drawn with half blocks (two pixels per text cell), so it
takes 3 text rows. While its agent works, it alternates with a second frame. Only these AIs have one:
Claude, DeepSeek, Codex (gpt), Gemini, Ollama and Apple's model (fm).
"""
from rich.style import Style
from rich.text import Text

# palette letter → color; "." is empty. Two frames each: idle, and the other half of the
# working animation (they alternate while the agent works).
ART = {
    # Claude Code's little orange critter (its feet shuffle)
    "claude": ([".oooooooo.",
                ".okooooko.",
                "oooooooooo",
                "oooooooooo",
                ".oooooooo.",
                ".o.o..o.o."],
               [".oooooooo.",
                ".okooooko.",
                "oooooooooo",
                "oooooooooo",
                ".oooooooo.",
                "o.o....o.o"], {"o": "#d97757", "k": "#1a1a1a"}),
    # a whale, for DeepSeek (it spouts)
    "deepseek": ([".........b.b",
                  "..........b.",
                  ".bbbbbbbbbb.",
                  "bwbbbbbbbbb.",
                  "bbbbbbbbbb..",
                  ".llllllll..."],
                 ["s.s......b.b",
                  ".s........b.",
                  ".bbbbbbbbbb.",
                  "bwbbbbbbbbb.",
                  "bbbbbbbbbb..",
                  ".llllllll..."], {"b": "#4d6bfe", "w": "#ffffff", "l": "#9fb0ff", "s": "#9fd8ff"}),
    # a woven knot, for Codex (it turns)
    "gpt": (["..wwww..",
             ".ww..ww.",
             "ww.ww.ww",
             "ww.ww.ww",
             ".ww..ww.",
             "..wwww.."],
            ["..wwww..",
             ".w.ww.w.",
             "w.w..w.w",
             "w.w..w.w",
             ".w.ww.w.",
             "..wwww.."], {"w": "#e8e8e8"}),
    # a four-point sparkle, for Gemini (it twinkles)
    "gemini": (["...a...",
                "..aba..",
                "abbcbba",
                "..aba..",
                "...a...",
                "......."],
               ["...c...",
                "...b...",
                ".bbabb.",
                "...b...",
                "...c...",
                "......."], {"a": "#4f8ff7", "b": "#8a7cf0", "c": "#d37ac2"}),
    # a llama, for Ollama (it blinks)
    "ollama": ([".w...w.",
                ".ww.ww.",
                ".wwwww.",
                ".kwwwk.",
                "..www..",
                "..wpw.."],
               [".w...w.",
                ".ww.ww.",
                ".wwwww.",
                ".wwwww.",
                "..www..",
                "..wpw.."], {"w": "#f2f2f2", "k": "#1a1a1a", "p": "#ffb3c7"}),
    # an apple with a leaf, for Apple's on-device model (the leaf flutters)
    "apple": (["...gg..",
               ".ss.ss.",
               "ssssss.",
               "sssss..",
               "ssssss.",
               ".ss.ss."],
              ["....gg.",
               ".ss.ss.",
               "ssssss.",
               "sssss..",
               "ssssss.",
               ".ss.ss."], {"s": "#b8bcc4", "g": "#7bd389"}),
}

ROWS = 6          # pixel rows on the card (3 text rows)


def which(name: str, agent=None) -> str | None:
    """The mascot for a staff member, or None. Added seats get one only for DeepSeek or Ollama."""
    if name in ("claude", "gemini", "gpt", "ollama"):
        return name
    if name == "fm":
        return "apple"
    if agent is not None:
        blob = " ".join(str(getattr(agent, k, "") or "") for k in ("name", "model", "base", "command")).lower()
        if "deepseek" in blob:
            return "deepseek"
        if type(agent).__name__ == "OllamaAgent":
            return "ollama"
    return None


def render(key: str, working: bool = False, frame: int = 0, dim: bool = False) -> Text:
    idle, busy, colors = ART[key]
    rows = busy if working and frame % 2 else idle
    return paint(rows, {c: ("#4a4a4a" if dim else v) for c, v in colors.items()})


def paint(rows: list[str], colors: dict[str, str], height: int = ROWS) -> Text:
    """Pixel rows (palette letters, "." empty) → half-block text, two pixels per cell."""
    width = max(len(r) for r in rows)
    grid = [list(r.ljust(width, ".")) for r in rows] + [["."] * width] * (height - len(rows))

    def col(c):
        return None if c == "." else colors[c]
    t = Text(no_wrap=True)
    for y in range(0, height, 2):
        if y:
            t.append("\n")
        for top, bottom in zip(grid[y], grid[y + 1]):
            a, b = col(top), col(bottom)
            if a is None and b is None:
                t.append(" ")
            elif a == b:
                t.append("█", Style(color=a))
            elif b is None:
                t.append("▀", Style(color=a))
            elif a is None:
                t.append("▄", Style(color=b))
            else:
                t.append("▀", Style(color=a, bgcolor=b))
    return t
