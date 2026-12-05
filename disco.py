"""Easter egg: type `disco` and the office throws an 8-second party.

A mirror ball drops on its string, spins and throws light around the room while the staff
dance along the bottom, then it's pulled back up and everyone gets back to work. No AI is
called and nothing is saved to the room.

frame() draws one picture as a grid of (char, color) cells. The dashboard turns it into a
Rich Text overlay (DiscoScreen); `office --plain` prints it with ANSI colors (plain()).
"""
import math
import random
import shutil
import sys
import time

SECONDS = 8.0
FPS = 12
DROP = 1.3            # seconds for the ball to come down
LIFT = 0.9            # seconds for it to go back up at the end
TRIGGERS = {"disco", "disco!", "/disco"}

PARTY = ["#ff5fd7", "#5fd7ff", "#ffd75f", "#87ff87", "#af87ff", "#ff8787", "#ffaf5f"]
SILVER = ["#f4f4f8", "#c8c8d4", "#9a9aae", "#6e6e84"]
STRING = "#6c6c6c"
COLORS = {"claude": "#e8a47c", "gemini": "#5fafff", "gpt": "#87d787", "fm": "#2ec4b6", "ollama": "#c3a6ff"}

# 3 rows x 3 columns each; the last row is the feet
POSES = [(" o ", "/|\\", "/ \\"), ("\\o/", " | ", "/ \\"), (" o/", "/| ", "/ \\"),
         ("\\o ", " |\\", "/ \\"), ("\\o/", " | ", " >\\"), (" o ", "<|>", "/ <")]


def is_trigger(line: str) -> bool:
    return line.strip().lower() in TRIGGERS


def _bounce(x: float) -> float:
    """Ease-out bounce, 0→1: the ball drops, bounces on its string and settles."""
    x = min(1.0, max(0.0, x))
    n, d = 7.5625, 2.75
    if x < 1 / d:
        return n * x * x
    if x < 2 / d:
        x -= 1.5 / d
        return n * x * x + 0.75
    if x < 2.5 / d:
        x -= 2.25 / d
        return n * x * x + 0.9375
    x -= 2.625 / d
    return n * x * x + 0.984375


def frame(t: float, w: int, h: int, dancers: list[tuple[str, str]]) -> list[list[tuple[str, str | None]]]:
    """The party at t seconds, w x h cells. dancers: (name, color) for each staff member."""
    grid: list[list[tuple[str, str | None]]] = [[(" ", None)] * w for _ in range(h)]
    f = int(t * FPS)
    rnd = random.Random(f)

    def put(x, y, s, color):
        y = int(y)
        if 0 <= y < h:
            for i, ch in enumerate(s):
                if 0 <= x + i < w and ch != "\0":
                    grid[y][x + i] = (ch, color)

    rx, ry = (7, 4) if h >= 24 else (5, 3)
    cx, rest = w // 2, ry + 3
    if t < DROP:
        cy = -ry - 1 + (rest + ry + 1) * _bounce(t / DROP)
    elif t > SECONDS - LIFT:
        cy = rest - (rest + ry + 2) * ((t - (SECONDS - LIFT)) / LIFT) ** 2
    else:
        cy = rest
    partying = DROP <= t <= SECONDS - LIFT

    # light: rotating beams from the ball, then sparkles
    if partying:
        for k in range(6):
            a = k * math.pi / 3 + t * 1.1
            color = PARTY[(k + f // 6) % len(PARTY)]
            for r in range(rx + 2, max(w, h * 2), 3):
                x, y = cx + int(r * math.cos(a)), cy + r * math.sin(a) / 2
                if y > cy:
                    put(x, y, "·" if r % 6 else "∙", color)
        for _ in range(max(12, w * h // 140)):
            put(rnd.randrange(w), rnd.randrange(h), rnd.choice("✦✧·*+"), rnd.choice(PARTY))

    # string and ball
    top = int(round(cy)) - ry
    for y in range(0, top):
        put(cx, y, "│", STRING)
    spin = f if partying else f // 3
    for dy in range(-ry, ry + 1):
        half = int(round(rx * math.sqrt(max(0.0, 1 - (dy / (ry + 0.5)) ** 2))))
        for dx in range(-half, half + 1):
            facet = ((dx + spin) // 2 + dy) % 4
            ch, color = "█▓▒░"[facet], SILVER[(facet + (dx < 0)) % len(SILVER)]
            if partying and (dx * 7 + dy * 13 + f) % 17 == 0:
                ch, color = "✦", PARTY[(dx + dy + f) % len(PARTY)]
            put(cx + dx, round(cy) + dy, ch, color)
    put(cx - 1, top - 1, "╓╖", STRING)

    # dancers and the sign
    if t >= DROP * 0.6:
        names = dancers or [("office", "#d97757")]
        slot = max(8, min(14, w // max(1, len(names))))
        x0 = (w - slot * len(names)) // 2
        for i, (name, color) in enumerate(names):
            pose = POSES[(f // 3 + i * 2) % len(POSES)] if partying else POSES[0]
            hop = 1 if partying and (f // 3 + i) % 4 == 0 else 0
            x = x0 + i * slot + (slot - 3) // 2
            for row, part in enumerate(pose):
                put(x, h - 5 + row - hop, part, color)
            label = name.upper()[:slot - 1]
            put(x0 + i * slot + (slot - len(label)) // 2, h - 1, label, color)
        if partying:
            sign = "✦  D I S C O  ✦"
            sx, sy = (w - len(sign)) // 2, min(h - 7, int(cy) + ry + 3)
            for i, ch in enumerate(sign):
                put(sx + i, sy, ch, PARTY[(i + f) % len(PARTY)] if ch.strip() else None)
    return grid


def tint(t: float) -> str | None:
    """The room light: dark while the ball comes down, a slow color wash during the party."""
    if DROP <= t <= SECONDS - LIFT:
        return PARTY[int(t * 2) % len(PARTY)]
    return None


def plain(dancers: list[tuple[str, str]], seconds: float = SECONDS):
    """The same party in an ordinary terminal (office --plain). Ctrl+C ends it early."""
    out = sys.stdout
    if not out.isatty():
        out.write("🪩  (the disco needs a real terminal)\n")
        return
    out.write("\033[?1049h\033[?25l")
    start = time.monotonic()
    try:
        while (t := time.monotonic() - start) < seconds:
            w, h = shutil.get_terminal_size((80, 24))
            rows = []
            for row in frame(t, w, h - 1, dancers):
                line, last = [], None
                for ch, color in row:
                    if color != last:
                        line.append("\033[0m" if color is None else
                                    "\033[38;2;%d;%d;%dm" % tuple(int(color[i:i + 2], 16) for i in (1, 3, 5)))
                        last = color
                    line.append(ch)
                rows.append("".join(line) + "\033[0m")
            out.write("\033[H" + "\n".join(rows))
            out.flush()
            time.sleep(max(0.0, 1 / FPS - (time.monotonic() - start - t)))
    except KeyboardInterrupt:
        pass
    finally:
        out.write("\033[0m\033[?25h\033[?1049l")
        out.flush()


try:                                  # the dashboard overlay (Textual is optional for plain use)
    from rich.text import Text
    from textual.color import Color
    from textual.screen import ModalScreen
    from textual.widgets import Static

    class DiscoScreen(ModalScreen):
        """Full-screen party over the dashboard. Any key or click ends it early."""
        CSS = """
        DiscoScreen { background: rgba(0,0,0,0.55); }
        #floor { width: 100%; height: 100%; background: transparent; }
        """

        def __init__(self, dancers: list[tuple[str, str]], seconds: float = SECONDS):
            super().__init__()
            self.dancers, self.seconds, self.start, self.done = dancers, seconds, 0.0, False

        def compose(self):
            yield Static(id="floor")

        def on_mount(self):
            self.start = time.monotonic()
            self.step()
            self.set_interval(1 / FPS, self.step)
            self.set_timer(self.seconds, self.close)

        def step(self):
            t = time.monotonic() - self.start
            floor = self.query_one("#floor", Static)
            text = Text(no_wrap=True, overflow="crop")
            for y, row in enumerate(frame(t, floor.size.width or 80, floor.size.height or 24, self.dancers)):
                if y:
                    text.append("\n")
                run, last = [], None
                for ch, color in row + [("", "end")]:
                    if color != last and run:
                        text.append("".join(run), style=f"bold {last}" if last else "")
                        run = []
                    run.append(ch)
                    last = color
            floor.update(text)
            light = tint(t)
            self.styles.background = (Color.parse(light).with_alpha(0.22) if light
                                      else Color(0, 0, 0, 0.55))
            try:
                self.app.screen_stack[0].query_one("#banner").styles.color = (PARTY[int(t * FPS) // 2 % len(PARTY)]
                                                              if light else "#5a5a5a")
            except Exception:
                pass

        def close(self):
            if not self.done:
                self.done = True
                self.dismiss(None)

        def on_key(self, event):
            event.stop()
            self.close()

        def on_click(self):
            self.close()
except ImportError:                   # pragma: no cover
    DiscoScreen = None
