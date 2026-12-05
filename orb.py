"""The Jarvis orb: a golden wireframe sphere, drawn in braille dots, built from your vault.

Every note in the vault is a bright node on the sphere and every [[link]] a glowing filament
between two of them. Around it spin broken rings and drifting sparks, and in the middle a core
that swells with your voice. Notes a request uses light up and get their names.

States: "listening" (pulses with the mic), "thinking" (rings race), "speaking" (rhythmic pulse),
"idle". Orb.frame() returns a grid of (char, color) cells; JarvisScreen shows it full screen.
"""
import math
import random

# dark amber → gold → white-hot
STOPS = [(0.0, (34, 18, 0)), (0.25, (110, 60, 6)), (0.5, (205, 128, 22)), (0.72, (250, 178, 48)),
         (0.88, (255, 214, 120)), (1.0, (255, 246, 220))]
SHADES = 12
BITS = ((0x01, 0x08), (0x02, 0x10), (0x04, 0x20), (0x40, 0x80))     # braille dot (x, y) → bit
SPEED = {"idle": 0.22, "listening": 0.3, "thinking": 1.25, "speaking": 0.45}


def _mix(t: float) -> str:
    t = max(0.0, min(1.0, t))
    for (a, ca), (b, cb) in zip(STOPS, STOPS[1:]):
        if t <= b:
            f = (t - a) / (b - a)
            return "#%02x%02x%02x" % tuple(int(x + (y - x) * f) for x, y in zip(ca, cb))
    return "#%02x%02x%02x" % STOPS[-1][1]


PALETTE = [_mix((i + 1) / SHADES) for i in range(SHADES)]
LABEL = "#c8913a"
LABEL_HOT = "#fff1c8"


def _rot(v, ay, ax):
    x, y, z = v
    c, s = math.cos(ay), math.sin(ay)
    x, z = x * c + z * s, -x * s + z * c
    c, s = math.cos(ax), math.sin(ax)
    y, z = y * c - z * s, y * s + z * c
    return x, y, z


def _norm(v):
    n = math.sqrt(sum(a * a for a in v)) or 1.0
    return tuple(a / n for a in v)


def _slerp(a, b, f):
    dot = max(-1.0, min(1.0, sum(x * y for x, y in zip(a, b))))
    om = math.acos(dot)
    if om < 1e-4:
        return a
    s = math.sin(om)
    return tuple((math.sin((1 - f) * om) * x + math.sin(f * om) * y) / s for x, y in zip(a, b))


class Orb:
    def __init__(self, names: list[str], edges: list[tuple[int, int]], private: set[int] | None = None,
                 seed: int = 11):
        rnd = random.Random(seed)
        if not names:                      # no vault: a constellation of nameless stars
            names = [""] * 24
            edges = [(i, (i * 7 + 3) % 24) for i in range(24)] + [(i, i + 1) for i in range(0, 23, 2)]
        self.names, self.private = names, private or set()
        n = len(names)
        golden = math.pi * (3 - math.sqrt(5))
        self.nodes = []
        for i in range(n):                 # Fibonacci sphere: even spread, the same every time
            y = 1 - 2 * (i + 0.5) / n
            r = math.sqrt(1 - y * y)
            a = golden * i + rnd.uniform(-0.15, 0.15)
            self.nodes.append(_norm((r * math.cos(a), y, r * math.sin(a))))
        self.edges = edges
        degree = [0] * n
        for a, b in edges:
            degree[a] += 1
            degree[b] += 1
        self.degree = degree
        # filaments: each link as an arc that bows a little outward
        self.arcs = []
        for a, b in edges:
            pa, pb = self.nodes[a], self.nodes[b]
            steps = 18
            pts = []
            for k in range(steps + 1):
                f = k / steps
                p = _slerp(pa, pb, f)
                bow = 1 + 0.09 * math.sin(math.pi * f)
                pts.append(tuple(c * bow for c in p))
            self.arcs.append(((a, b), pts))
        self.dust = [(_norm((rnd.gauss(0, 1), rnd.gauss(0, 1), rnd.gauss(0, 1))), rnd.uniform(0.82, 1.18),
                      rnd.random()) for _ in range(420)]
        self.rings = []                    # broken rings: (normal, radius, speed, arcs, brightness)
        for _ in range(10):
            normal = _norm((rnd.uniform(-1, 1), rnd.uniform(-1, 1), rnd.uniform(-1, 1)))
            spans = []
            start = rnd.uniform(0, 2 * math.pi)
            for _ in range(rnd.randint(2, 4)):
                length = rnd.uniform(0.4, 1.9)
                spans.append((start, length))
                start += length + rnd.uniform(0.3, 1.2)
            self.rings.append((normal, rnd.uniform(0.55, 1.22), rnd.choice((-1, 1)) * rnd.uniform(0.3, 1.0),
                               spans, rnd.uniform(0.6, 0.95)))
        # a faint lattice of latitude lines, like a hologram's wireframe
        self.lattice = []
        for lat in (-0.75, -0.45, -0.15, 0.15, 0.45, 0.75):
            r = math.sqrt(1 - lat * lat)
            self.lattice.append([(r * math.cos(a / 60 * 2 * math.pi), lat, r * math.sin(a / 60 * 2 * math.pi))
                                 for a in range(60)])
        self.sparks = [(_norm((rnd.gauss(0, 1), rnd.gauss(0, 1), rnd.gauss(0, 1))), rnd.random()) for _ in range(70)]

    def frame(self, t: float, w: int, h: int, state: str = "idle", level: float = 0.0,
              highlight: set[str] | None = None, labels: int = 7) -> list[list[tuple[str, str | None]]]:
        pw, ph = w * 2, h * 4
        buf = [[0.0] * pw for _ in range(ph)]
        highlight = {s.lower() for s in (highlight or ())}
        pulse = {"listening": 0.06 * level + 0.015 * math.sin(t * 9),
                 "speaking": 0.035 * (0.5 + 0.5 * math.sin(t * 7.3)) * (0.6 + 0.4 * math.sin(t * 2.1)),
                 "thinking": 0.02 * math.sin(t * 3)}.get(state, 0.01 * math.sin(t * 1.5))
        radius = min(pw, ph) * 0.40 * (1 + pulse)
        cx, cy = pw / 2, ph / 2
        ay, ax = t * SPEED.get(state, 0.25), 0.38 + 0.08 * math.sin(t * 0.3)

        def plot(x, y, b):
            xi, yi = int(x), int(y)
            if 0 <= xi < pw and 0 <= yi < ph and b > buf[yi][xi]:
                buf[yi][xi] = b

        def project(p):
            x, y, z = _rot(p, ay, ax)
            s = radius / (1 - 0.22 * z)          # a little perspective: the near side is bigger
            return cx + x * s, cy - y * s, z

        def depth(z):
            return 0.28 + 0.72 * (z + 1) / 2

        # drifting dust on shells around the sphere
        for p, shell, ph_ in self.dust:
            twinkle = 0.5 + 0.5 * math.sin(t * (1.5 + 3 * ph_) + ph_ * 40)
            x, y, z = project(tuple(c * shell for c in p))
            plot(x, y, 0.5 * depth(z) * (0.4 + 0.6 * twinkle))
        for line in self.lattice:
            for k, p in enumerate(line):
                x, y, z = project(p)
                if z > -0.2 and (k + int(t * 6)) % 3:
                    plot(x, y, 0.3 * depth(z))
        # the rim: the sphere's glowing outline, in flickering segments
        rim = radius * 1.04
        steps = int(2 * math.pi * rim / 1.3)
        for k in range(steps):
            a = 2 * math.pi * k / steps
            seg = math.sin(a * 7 + t * 2.3) + math.sin(a * 3 - t * 1.1)
            if seg > -0.3:
                plot(cx + math.cos(a) * rim, cy + math.sin(a) * rim, 0.55 + 0.2 * seg)
        # broken rings
        spin = {"thinking": 2.6, "listening": 1.0 + 1.5 * level}.get(state, 1.0)
        for normal, r, speed, spans, bright in self.rings:
            u = _norm((normal[1], -normal[0], 0.0)) if abs(normal[2]) < 0.9 else _norm((0.0, normal[2], -normal[1]))
            v = (normal[1] * u[2] - normal[2] * u[1], normal[2] * u[0] - normal[0] * u[2],
                 normal[0] * u[1] - normal[1] * u[0])
            off = t * speed * spin
            for start, length in spans:
                steps = max(8, int(length * r * radius / 1.4))
                for k in range(steps + 1):
                    a = start + off + length * k / steps
                    p = tuple(r * (math.cos(a) * u[i] + math.sin(a) * v[i]) for i in range(3))
                    x, y, z = project(p)
                    plot(x, y, bright * depth(z))
        # vault links: glowing filaments
        for (a, b), pts in self.arcs:
            hot = self.names[a].lower() in highlight or self.names[b].lower() in highlight
            base = 0.95 if hot else 0.5
            flow = (t * 0.8 + a * 0.37) % 1.0         # a bright bead runs along each link
            for k, p in enumerate(pts):
                x, y, z = project(p)
                bead = 0.35 if abs(k / (len(pts) - 1) - flow) < 0.07 else 0.0
                plot(x, y, min(1.0, (base + bead) * depth(z)))
        # sparks thrown off the surface (longer when talking)
        reach = {"listening": 0.12 + 0.35 * level, "speaking": 0.1 + 0.18 * (0.5 + 0.5 * math.sin(t * 7.3)),
                 "thinking": 0.2}.get(state, 0.08)
        for p, ph_ in self.sparks:
            life = (t * 0.6 + ph_) % 1.0
            for k in range(4):
                d = 1.02 + reach * (life + k * 0.05)
                x, y, z = project(tuple(c * d for c in p))
                plot(x, y, (1 - life) * 0.8 * depth(z))
        # the core: two counter-rotating arcs in the middle, bright with your voice
        core = {"listening": 0.55 + 0.45 * level, "speaking": 0.75, "thinking": 0.9}.get(state, 0.45)
        for rr, sp, span in ((0.18, 1.7, 4.6), (0.3, -1.1, 3.8), (0.42, 0.6, 2.2)):
            rr *= radius * (1 + (0.5 * level if state == "listening" else 0))
            for k in range(int(span * rr) + 1):
                a = t * sp + span * k / max(1, int(span * rr))
                plot(cx + math.cos(a) * rr, cy + math.sin(a) * rr, core)
        # notes: bright nodes; the ones in use flare
        placed = []
        for i, p in enumerate(self.nodes):
            x, y, z = project(p)
            hot = self.names[i].lower() in highlight
            size = 2 if hot or self.degree[i] >= 5 else 1
            b = 1.0 if hot else min(1.0, (0.7 + 0.04 * self.degree[i]) * depth(z))
            for dx in range(-size + 1, size):
                for dy in range(-size + 1, size):
                    plot(x + dx, y + dy, b)
            placed.append((i, x, y, z, hot))

        grid: list[list[tuple[str, str | None]]] = []
        for row in range(h):
            line = []
            for col in range(w):
                bits, top = 0, 0.0
                for dy in range(4):
                    r_ = buf[row * 4 + dy]
                    for dx in range(2):
                        b = r_[col * 2 + dx]
                        if b > 0.04:
                            bits |= BITS[dy][dx]
                            top = max(top, b)
                line.append((chr(0x2800 + bits), PALETTE[min(SHADES - 1, int(math.sqrt(top) * SHADES))]) if bits
                            else (" ", None))
            grid.append(line)

        # names next to the nearest (and the lit) notes; private notes stay nameless
        if labels and any(self.names):
            taken = set()
            order = sorted(placed, key=lambda q: (not q[4], -q[3]))
            shown = 0
            for i, x, y, z, hot in order:
                if shown >= labels and not hot:
                    break
                if not self.names[i] or (z < 0.15 and not hot):
                    continue
                text = "🔒 private" if i in self.private else self.names[i][:22]
                row, col = int(y / 4), int(x / 2) + 2
                if not (0 <= row < h) or col + len(text) >= w:
                    continue
                cells = {(row, c) for c in range(col - 1, col + len(text) + 1)}
                if cells & taken:
                    continue
                taken |= cells
                for k, ch in enumerate(text):
                    grid[row][col + k] = (ch, LABEL_HOT if hot else LABEL)
                if text.startswith("🔒"):
                    grid[row][col + 1] = ("", None)        # the lock is two cells wide
                shown += 1
        return grid


try:                                       # the full-screen view (Textual is optional for tests)
    import time

    from rich.text import Text
    from textual.binding import Binding
    from textual.screen import ModalScreen
    from textual.widgets import Static

    def to_text(grid) -> Text:
        text = Text(no_wrap=True, overflow="crop")
        for y, row in enumerate(grid):
            if y:
                text.append("\n")
            run, last = [], "start"
            for ch, color in row + [("", "end")]:
                if color != last and run:
                    text.append("".join(run), style=f"bold {last}" if last and last != "start" else "")
                    run = []
                run.append(ch)
                last = color
        return text

    class JarvisScreen(ModalScreen):
        """The orb over the dimmed office while you talk to it and while it answers.
        Ctrl+T talks / sends, Esc cancels or hushes, any other key or a click closes it."""
        CSS = """
        JarvisScreen { background: rgba(4,2,0,0.78); align: center middle; }
        #orb-canvas { width: 100%; height: 1fr; background: transparent; }
        #orb-state { width: 100%; height: 1; content-align: center middle; color: #ffcf6a; text-style: bold; }
        #orb-caption { width: 100%; height: auto; max-height: 5; padding: 0 8 1 8; content-align: center top;
                       text-align: center; color: #e8c27a; }
        """
        FPS = 14
        BINDINGS = [Binding("escape", "esc", show=False)]     # before the app's own Esc (stop run)

        def __init__(self, orb: Orb, source):
            super().__init__()
            self.orb, self.source, self.start, self.closing = orb, source, time.monotonic(), False

        def compose(self):
            yield Static(id="orb-canvas")
            yield Static(id="orb-state")
            yield Static(id="orb-caption")

        def on_mount(self):
            self.step()
            self.set_interval(1 / self.FPS, self.step)

        def step(self):
            info = self.source()              # {"state", "level", "caption", "label", "highlight", "done"}
            if info.get("done"):
                return self.close()
            canvas = self.query_one("#orb-canvas", Static)
            w, h = canvas.size.width or 80, canvas.size.height or 24
            grid = self.orb.frame(time.monotonic() - self.start, w, h, info.get("state", "idle"),
                                  info.get("level", 0.0), info.get("highlight"))
            canvas.update(to_text(grid))
            label = info.get("label", "")
            dots = "·" * (1 + int(time.monotonic() * 3) % 3)
            self.query_one("#orb-state", Static).update(
                Text(f"◖ {label} {dots} ◗" if label else "", style="bold #ffcf6a"))
            self.query_one("#orb-caption", Static).update(Text(info.get("caption", ""), style="#e8c27a"))

        def close(self):
            if not self.closing:
                self.closing = True
                self.dismiss(None)

        def action_esc(self):
            self.app.action_stop()              # cancels listening, hushes, or stops the run
            self.close()

        def on_key(self, event):
            if event.key in ("escape", "ctrl+t"):  # Ctrl+T is the app's talk key (it sends early)
                return
            event.stop()
            self.close()

        def on_click(self):
            self.close()
except ImportError:                        # pragma: no cover
    JarvisScreen = None
