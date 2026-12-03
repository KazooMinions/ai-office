"""The shared room: every message, with who said it, in SQLite."""
import sqlite3
import time

import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY,
    started REAL NOT NULL,
    ended REAL,
    manager_session TEXT,
    minutes_path TEXT
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES sessions(id),
    ts REAL NOT NULL,
    speaker TEXT NOT NULL,      -- you | manager | claude | gemini | gpt | system
    kind TEXT NOT NULL,         -- prompt | plan | task | result | error | final | note
    round INTEGER,
    content TEXT NOT NULL,
    private INTEGER NOT NULL DEFAULT 0   -- 1: contains private-note text; withheld from cloud agents
);
CREATE INDEX IF NOT EXISTS messages_session ON messages(session_id, id);
CREATE TABLE IF NOT EXISTS calls (          -- one row per CLI call, for /usage
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    agent TEXT NOT NULL,        -- manager | claude | gemini | gpt
    purpose TEXT NOT NULL,      -- plan | task | direct | minutes | ping
    seconds REAL NOT NULL,
    ok INTEGER NOT NULL,
    in_tokens INTEGER,          -- NULL when the CLI doesn't report it
    out_tokens INTEGER,
    cost_usd REAL,              -- API-equivalent cost, only Claude reports it
    error TEXT
);
CREATE TABLE IF NOT EXISTS tasks (          -- what the manager delegated, for /tasks and /brief
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL,
    request_id INTEGER NOT NULL,            -- messages.id of the user's prompt
    round INTEGER NOT NULL,
    agent TEXT NOT NULL,
    task TEXT NOT NULL,
    status TEXT NOT NULL,       -- working | done | error | stopped
    started REAL NOT NULL,
    finished REAL,
    result_id INTEGER           -- messages.id of the result or error
);
CREATE TABLE IF NOT EXISTS outputs (        -- files saved from agents' code blocks
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    agent TEXT NOT NULL,
    path TEXT NOT NULL,
    lines INTEGER NOT NULL,
    sha TEXT NOT NULL
);
"""


class Room:
    def __init__(self, path=None):
        self.db = sqlite3.connect(path or config.DB_PATH)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(messages)")}
        if "private" not in cols:            # databases made before privacy tiers
            self.db.execute("ALTER TABLE messages ADD COLUMN private INTEGER NOT NULL DEFAULT 0")
        scols = {r[1] for r in self.db.execute("PRAGMA table_info(sessions)")}
        for col in ("manager", "workspace"):   # added for /resume
            if col not in scols:
                self.db.execute(f"ALTER TABLE sessions ADD COLUMN {col} TEXT")
        self.session_id = self.db.execute(
            "INSERT INTO sessions(started) VALUES (?)", (time.time(),)
        ).lastrowid
        self.db.commit()

    def post(self, speaker: str, kind: str, content: str, round: int | None = None,
             private: bool = False) -> int:
        mid = self.db.execute(
            "INSERT INTO messages(session_id, ts, speaker, kind, round, content, private) "
            "VALUES (?,?,?,?,?,?,?)",
            (self.session_id, time.time(), speaker, kind, round, content, int(private)),
        ).lastrowid
        self.db.commit()
        return mid

    def since(self, after_id: int = 0) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM messages WHERE session_id=? AND id>? ORDER BY id",
            (self.session_id, after_id),
        ).fetchall()

    def last_id(self) -> int:
        row = self.db.execute(
            "SELECT MAX(id) FROM messages WHERE session_id=?", (self.session_id,)
        ).fetchone()
        return row[0] or 0

    # ---- metering ----
    def record_call(self, agent, purpose, seconds, ok, in_tokens=None, out_tokens=None,
                    cost_usd=None, error=None):
        self.db.execute(
            "INSERT INTO calls(session_id, ts, agent, purpose, seconds, ok, in_tokens, out_tokens, "
            "cost_usd, error) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (self.session_id, time.time(), agent, purpose, seconds, int(ok), in_tokens, out_tokens,
             cost_usd, error))
        self.db.commit()

    def usage(self, since_ts: float | None = None, this_session: bool = False):
        where, args = ["1=1"], []
        if this_session:
            where.append("session_id=?"); args.append(self.session_id)
        if since_ts is not None:
            where.append("ts>=?"); args.append(since_ts)
        return self.db.execute(
            "SELECT agent, COUNT(*) calls, SUM(ok) ok, SUM(seconds) seconds, SUM(in_tokens) tin, "
            "SUM(out_tokens) tout, SUM(cost_usd) cost FROM calls WHERE " + " AND ".join(where) +
            " GROUP BY agent ORDER BY calls DESC", args).fetchall()

    def last_limit_errors(self):
        """Newest error per agent that mentions a usage or rate limit."""
        return self.db.execute(
            "SELECT agent, MAX(ts) ts, error FROM calls WHERE ok=0 AND "
            "(error LIKE '%limit%' OR error LIKE '%quota%' OR error LIKE '%429%') GROUP BY agent"
        ).fetchall()

    # ---- tasks ----
    def add_task(self, request_id, round, agent, task) -> int:
        tid = self.db.execute(
            "INSERT INTO tasks(session_id, request_id, round, agent, task, status, started) "
            "VALUES (?,?,?,?,?,?,?)",
            (self.session_id, request_id, round, agent, task, "working", time.time())).lastrowid
        self.db.commit()
        return tid

    def finish_task(self, tid, status, result_id=None):
        self.db.execute("UPDATE tasks SET status=?, finished=?, result_id=? WHERE id=?",
                        (status, time.time(), result_id, tid))
        self.db.commit()

    def tasks(self, request_id=None):
        if request_id is None:
            return self.db.execute("SELECT * FROM tasks WHERE session_id=? ORDER BY id",
                                   (self.session_id,)).fetchall()
        return self.db.execute("SELECT * FROM tasks WHERE request_id=? ORDER BY id",
                               (request_id,)).fetchall()

    def prompts(self, limit=5):
        return self.db.execute(
            "SELECT * FROM messages WHERE session_id=? AND speaker='you' AND kind='prompt' "
            "ORDER BY id DESC LIMIT ?", (self.session_id, limit)).fetchall()

    def last(self, speaker, kind):
        return self.db.execute(
            "SELECT * FROM messages WHERE session_id=? AND speaker=? AND kind=? ORDER BY id DESC LIMIT 1",
            (self.session_id, speaker, kind)).fetchone()

    # ---- outputs ----
    def add_output(self, agent, path, lines, sha):
        self.db.execute("INSERT INTO outputs(session_id, ts, agent, path, lines, sha) VALUES (?,?,?,?,?,?)",
                        (self.session_id, time.time(), agent, str(path), lines, sha))
        self.db.commit()

    def output_by_sha(self, sha):
        return self.db.execute("SELECT * FROM outputs WHERE session_id=? AND sha=?",
                               (self.session_id, sha)).fetchone()

    def outputs(self, limit=50):
        return self.db.execute("SELECT * FROM outputs WHERE session_id=? ORDER BY id DESC LIMIT ?",
                               (self.session_id, limit)).fetchall()

    # ---- sessions: /sessions and /resume ----
    def save_manager(self, manager: str, manager_session: str | None, workspace: str):
        self.db.execute("UPDATE sessions SET manager=?, manager_session=?, workspace=? WHERE id=?",
                        (manager, manager_session, workspace, self.session_id))
        self.db.commit()

    def sessions(self, limit=15):
        """Earlier sessions that had at least one request, newest first."""
        return self.db.execute(
            "SELECT s.*, COUNT(m.id) prompts, MIN(m.id) first_id, MAX(m.ts) last_ts, "
            "(SELECT content FROM messages WHERE session_id=s.id AND speaker='you' AND kind='prompt' "
            " ORDER BY id LIMIT 1) title "
            "FROM sessions s JOIN messages m ON m.session_id=s.id AND m.speaker='you' AND m.kind='prompt' "
            "GROUP BY s.id ORDER BY last_ts DESC LIMIT ?", (limit,)).fetchall()

    def session(self, sid: int):
        return self.db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()

    def switch(self, sid: int):
        """Continue session sid. The empty session this run started with is dropped."""
        if not self.db.execute("SELECT 1 FROM messages WHERE session_id=?", (self.session_id,)).fetchone():
            for table in ("calls", "tasks", "outputs"):
                self.db.execute(f"DELETE FROM {table} WHERE session_id=?", (self.session_id,))
            self.db.execute("DELETE FROM sessions WHERE id=?", (self.session_id,))
        self.session_id = sid
        self.db.execute("UPDATE sessions SET ended=NULL WHERE id=?", (sid,))
        self.db.commit()

    def count_prompts(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM messages WHERE session_id=? AND speaker='you' "
                               "AND kind='prompt'", (self.session_id,)).fetchone()[0]

    def answers(self, limit=10):
        """Replies meant for the user, newest first: manager finals, direct replies, reviews."""
        return self.db.execute(
            "SELECT * FROM messages WHERE session_id=? AND ((speaker='manager' AND kind='final') "
            "OR (kind IN ('result','review') AND round IS NULL)) ORDER BY id DESC LIMIT ?",
            (self.session_id, limit)).fetchall()

    def history(self, limit=200) -> list[str]:
        """Your earlier prompts across sessions, oldest first (for the ↑ key)."""
        rows = self.db.execute("SELECT content FROM messages WHERE speaker='you' AND kind='prompt' "
                               "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [r[0] for r in reversed(rows)]

    def end(self, manager_session: str | None, minutes_path: str | None):
        self.db.execute(
            "UPDATE sessions SET ended=?, manager_session=?, minutes_path=? WHERE id=?",
            (time.time(), manager_session, minutes_path, self.session_id),
        )
        self.db.commit()


def render(rows, limit_chars: int | None = None, show_private: bool = False) -> str:
    """Transcript text for prompts. With limit_chars, keeps the newest messages.
    Private messages are withheld unless show_private (only for local agents)."""
    lines = []
    for r in rows:
        tag = r["speaker"] + (f" ({r['kind']}, round {r['round']})" if r["round"] else f" ({r['kind']})")
        body = r["content"] if show_private or not r["private"] else \
            "[private: withheld from cloud agents; handled on-device]"
        lines.append(f"[{tag}]\n{body}")
    text = "\n\n".join(lines)
    if limit_chars and len(text) > limit_chars:
        text = "…(earlier messages cut)…\n" + text[-limit_chars:]
    return text
