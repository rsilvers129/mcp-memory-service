"""WOPR agent message board, v2 (rsilvers129 fork, 2026-12-03).

rsilvers: "It should know that it can see whatever agents are working, and know when it is appropriate to ask them
things. As well as check for messages to itself." Then, after reading a friend's LOCAL-BOARD-STARTER design: "Take his
best ideas into ours."

Taken from that design:
- messages are append-only: a reply, ack or done is a NEW row pointing at the row it answers (reply_to); nothing is
  edited, so concurrent writers cannot lose each other's work;
- kinds: note, question, handoff, answer, ack, done, blocked;
- a read CURSOR per agent (each message shown to its addressee once) - except open HANDOFFS, which keep being shown until
  the addressee acks or closes them; a sender can list its handoffs nobody has picked up;
- addressing by name, by 'role:<role>', or to everyone ('*' / empty);
- permanent agent names with role, session id, folder, state (working|idle|ended) and last_seen;
- MEMOS per agent (append-only; newest = current) so a session gets its bearings back after compaction or a restart;
- CLAIMS: 30-minute leases on a file, folder or branch so two agents do not edit the same thing;
- the sender comes from who the process is (X-Agent-ID header, set when the agent is configured or launched), not from
  message text. A tool argument is used only when the header is missing or one of the shared generic identities.
- short messages: max 20,000 chars; anything long goes in a file or a memory that the message names.
Kept from ours: it is a network service (works for every machine on the tailnet and the sandboxes), behind the memory
service's API key and access log. SQLite in WAL mode, busy_timeout 3 s.
"""
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel

from .oauth.middleware import require_read_access, require_write_access

EST = timezone(timedelta(hours=-5))
ACTIVE_MINUTES = int(os.getenv("MCP_AGENT_ACTIVE_MINUTES", "30"))
MAX_BODY = 20_000
KINDS = ("note", "question", "handoff", "answer", "ack", "done", "blocked")
GENERIC_IDS = {s.strip() for s in os.getenv("MCP_GENERIC_AGENT_IDS", "claude-code@wopr,opencode-sandbox@wopr").split(",") if s.strip()}

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents(
  name TEXT PRIMARY KEY, role TEXT, session_id TEXT, cwd TEXT, model TEXT, where_ TEXT,
  working_on TEXT, state TEXT NOT NULL DEFAULT 'idle', first_seen REAL, last_seen REAL NOT NULL);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('note','question','handoff','answer','ack','done','blocked')),
  sender TEXT NOT NULL, recipient TEXT, reply_to INTEGER REFERENCES messages(id),
  subject TEXT, body TEXT NOT NULL, meta TEXT NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS messages_recipient ON messages(recipient, id);
CREATE INDEX IF NOT EXISTS messages_reply_to ON messages(reply_to);
CREATE TABLE IF NOT EXISTS cursors(agent TEXT PRIMARY KEY, last_id INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS memos(id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT NOT NULL, ts REAL NOT NULL, body TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS memos_agent ON memos(agent, id);
CREATE TABLE IF NOT EXISTS claims(path TEXT PRIMARY KEY, holder TEXT NOT NULL, expires REAL NOT NULL, note TEXT);
"""


def _db_path() -> str:
    p = os.getenv("MCP_BOARD_DB")
    if p:
        return p
    mem = os.getenv("MCP_MEMORY_SQLITE_PATH", os.path.expanduser("~/.local/share/mcp-memory/memory.db"))
    return os.path.join(os.path.dirname(mem), "board.db")


_initialised = False
_init_lock = threading.Lock()


def _conn() -> sqlite3.Connection:
    global _initialised
    c = sqlite3.connect(_db_path(), timeout=15, isolation_level=None)  # explicit transactions (see _db)
    c.row_factory = sqlite3.Row
    # 12-03: on the RAID5 every commit's fsync takes ~0.1 s, so a burst of writers queued past a 3 s timeout.
    # WAL + synchronous=NORMAL is crash-safe (a power cut can lose only the last commits) and needs no fsync per commit.
    c.execute("PRAGMA busy_timeout = 15000")
    c.execute("PRAGMA synchronous = NORMAL")
    c.execute("PRAGMA foreign_keys = ON")
    if not _initialised:
        with _init_lock:
            if not _initialised:
                c.execute("PRAGMA journal_mode = WAL")
                c.executescript(SCHEMA)
                _initialised = True
    return c


@contextmanager
def _db():
    """One short IMMEDIATE transaction per call, connection always closed. IMMEDIATE takes the write lock up front, so
    a read that later writes can never hit SQLITE_BUSY on upgrade (12-03: 'database is locked' under concurrent hooks);
    busy_timeout makes other callers wait up to 3 s instead."""
    c = _conn()
    try:
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
    finally:
        c.close()


def _est(ts: Optional[float]) -> Optional[str]:
    return datetime.fromtimestamp(ts, timezone.utc).astimezone(EST).strftime("%Y-%m-%d %H:%M EST") if ts else None


def who_is(header: Optional[str], arg: Optional[str]) -> str:
    """Sender identity: the configured header wins; an argument only fills in for a missing or generic header."""
    h = (header or "").strip()
    a = (arg or "").strip()
    name = h if (h and h not in GENERIC_IDS) else (a or h)
    if not name:
        raise ValueError("unknown agent: configure an X-Agent-ID header (or BOARD_AGENT) or pass 'agent'")
    return name[:120]


def _msg(r: sqlite3.Row) -> Dict[str, Any]:
    d = {"id": r["id"], "kind": r["kind"], "from": r["sender"], "to": r["recipient"] or "*", "sent": _est(r["ts"]),
         "body": r["body"]}
    if r["subject"]:
        d["subject"] = r["subject"]
    if r["reply_to"]:
        d["reply_to"] = r["reply_to"]
    if r["meta"] and r["meta"] != "{}":
        d["meta"] = json.loads(r["meta"])
    return d


def _role(c, me: str) -> str:
    r = c.execute("SELECT role FROM agents WHERE name=?", (me,)).fetchone()
    return (r["role"] or "") if r else ""


# ---- agents --------------------------------------------------------------------------------------------------------

def checkin(me: str, working_on: str = "", role: str = "", model: str = "", where: str = "", session_id: str = "",
            cwd: str = "", state: str = "working") -> Dict[str, Any]:
    now = time.time()
    if state not in ("working", "idle", "ended"):
        state = "working"
    with _db() as c:
        c.execute("""INSERT INTO agents(name, role, session_id, cwd, model, where_, working_on, state, first_seen, last_seen)
                     VALUES(?,?,?,?,?,?,?,?,?,?)
                     ON CONFLICT(name) DO UPDATE SET
                       role=COALESCE(NULLIF(excluded.role,''), agents.role),
                       session_id=COALESCE(NULLIF(excluded.session_id,''), agents.session_id),
                       cwd=COALESCE(NULLIF(excluded.cwd,''), agents.cwd),
                       model=COALESCE(NULLIF(excluded.model,''), agents.model),
                       where_=COALESCE(NULLIF(excluded.where_,''), agents.where_),
                       working_on=COALESCE(NULLIF(excluded.working_on,''), agents.working_on),
                       state=excluded.state, last_seen=excluded.last_seen""",
                  (me, role[:60], session_id[:120], cwd[:300], model[:120], where[:200], working_on[:500], state, now, now))
        c.execute("INSERT OR IGNORE INTO cursors(agent, last_id) VALUES(?, 0)", (me,))
    out = {"agent": me, "checked_in": _est(now), "state": state}
    out.update(counts(me))
    return out


def who(minutes: int = ACTIVE_MINUTES, include_idle: bool = True) -> List[Dict[str, Any]]:
    cutoff = time.time() - minutes * 60
    with _db() as c:
        rows = c.execute("SELECT * FROM agents WHERE last_seen >= ? AND state <> 'ended' ORDER BY last_seen DESC",
                         (cutoff,)).fetchall()
    return [{"agent": r["name"], "role": r["role"], "state": r["state"], "working_on": r["working_on"],
             "model": r["model"], "where": r["where_"], "cwd": r["cwd"], "last_seen": _est(r["last_seen"])}
            for r in rows if include_idle or r["state"] == "working"]


# ---- messages ------------------------------------------------------------------------------------------------------

def post(me: str, to: str, body: str, kind: str = "note", reply_to: Optional[int] = None, subject: str = "",
         meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    kind = (kind or "note").strip().lower()
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    if not (body or "").strip():
        raise ValueError("'body' is required")
    if len(body) > MAX_BODY:
        raise ValueError(f"message too long ({len(body)} chars; max {MAX_BODY}) - put long text in a file or a memory and name it")
    to = (to or "").strip()
    recipient = None if to in ("", "*", "all") else to[:120]
    if kind in ("ack", "done", "answer") and not reply_to:
        raise ValueError(f"a '{kind}' must have reply_to = the id it answers or closes")
    now = time.time()
    with _db() as c:
        if reply_to and not c.execute("SELECT 1 FROM messages WHERE id=?", (int(reply_to),)).fetchone():
            raise ValueError(f"reply_to {reply_to}: no such message")
        cur = c.execute("INSERT INTO messages(ts, kind, sender, recipient, reply_to, subject, body, meta) VALUES(?,?,?,?,?,?,?,?)",
                        (now, kind, me, recipient, int(reply_to) if reply_to else None, (subject or "")[:200], body,
                         json.dumps(meta or {})))
        mid = cur.lastrowid
        c.execute("UPDATE agents SET last_seen=? WHERE name=?", (now, me))
        note = None
        if recipient and not recipient.startswith("role:"):
            seen = c.execute("SELECT last_seen, state FROM agents WHERE name=?", (recipient,)).fetchone()
            if not seen:
                note = f"no agent named '{recipient}' has checked in yet; it will see this when it does"
            elif seen["last_seen"] < now - ACTIVE_MINUTES * 60 or seen["state"] != "working":
                note = f"'{recipient}' is {seen['state']}, last seen {_est(seen['last_seen'])}; an idle agent sees this at its next prompt"
    out = {"id": mid, "kind": kind, "to": recipient or "*", "sent": _est(now)}
    if note:
        out["note"] = note
    return out


def _new_query(me: str, role: str):
    return ("""SELECT * FROM messages WHERE id > COALESCE((SELECT last_id FROM cursors WHERE agent=?), 0) AND sender <> ?
               AND (recipient = ? OR recipient = ? OR recipient IS NULL) ORDER BY id""",
            (me, me, me, "role:" + role if role else "\x00"))


def _open_handoffs_query(me: str, role: str):
    return ("""SELECT h.* FROM messages h WHERE h.kind='handoff' AND (h.recipient = ? OR h.recipient = ?)
               AND NOT EXISTS (SELECT 1 FROM messages r WHERE r.reply_to = h.id AND r.sender = ? AND r.kind IN ('ack','done'))
               ORDER BY h.id""", (me, "role:" + role if role else "\x00", me))


def inbox(me: str, move_cursor: bool = True, limit: int = 50) -> Dict[str, Any]:
    """New messages for me (each shown once; the cursor moves) + my open handoffs (shown until acked/done)."""
    with _db() as c:
        role = _role(c, me)
        c.execute("INSERT OR IGNORE INTO cursors(agent, last_id) VALUES(?, 0)", (me,))
        q, a = _new_query(me, role)
        new = c.execute(q + f" LIMIT {max(1, min(int(limit), 200))}", a).fetchall()
        q2, a2 = _open_handoffs_query(me, role)
        handoffs = c.execute(q2, a2).fetchall()
        if move_cursor and new:
            c.execute("UPDATE cursors SET last_id=? WHERE agent=? AND last_id < ?", (new[-1]["id"], me, new[-1]["id"]))
        c.execute("UPDATE agents SET last_seen=? WHERE name=?", (time.time(), me))
    new_ids = {r["id"] for r in new}
    return {"new": [_msg(r) for r in new],
            "open_handoffs": [_msg(r) for r in handoffs if r["id"] not in new_ids]}


def counts(me: str) -> Dict[str, int]:
    with _db() as c:
        role = _role(c, me)
        q, a = _new_query(me, role)
        n = len(c.execute(q, a).fetchall())
        q2, a2 = _open_handoffs_query(me, role)
        h = len(c.execute(q2, a2).fetchall())
    return {"unread": n, "open_handoffs": h}


def unpicked(me: str) -> List[Dict[str, Any]]:
    """Handoffs I sent that nobody has acked or closed."""
    with _db() as c:
        rows = c.execute("""SELECT h.* FROM messages h WHERE h.kind='handoff' AND h.sender=?
                            AND NOT EXISTS (SELECT 1 FROM messages r WHERE r.reply_to=h.id AND r.kind IN ('ack','done'))
                            ORDER BY h.id""", (me,)).fetchall()
    return [_msg(r) for r in rows]


def thread(mid: int) -> List[Dict[str, Any]]:
    with _db() as c:
        root = int(mid)
        while True:  # climb to the first row of the thread
            r = c.execute("SELECT reply_to FROM messages WHERE id=?", (root,)).fetchone()
            if not r:
                raise ValueError(f"no message {mid}")
            if not r["reply_to"]:
                break
            root = r["reply_to"]
        rows = c.execute("""WITH RECURSIVE t(id) AS (SELECT ? UNION ALL SELECT m.id FROM messages m JOIN t ON m.reply_to = t.id)
                            SELECT m.* FROM messages m JOIN t USING (id) ORDER BY m.id""", (root,)).fetchall()
    return [_msg(r) for r in rows]


def close(me: str, mid: int, kind: str, text: str = "") -> Dict[str, Any]:
    with _db() as c:
        r = c.execute("SELECT sender FROM messages WHERE id=?", (int(mid),)).fetchone()
    if not r:
        raise ValueError(f"no message {mid}")
    return post(me, r["sender"], text or ("got it" if kind == "ack" else "done"), kind=kind, reply_to=int(mid))


# ---- memos and claims ----------------------------------------------------------------------------------------------

def memo_save(me: str, body: str) -> Dict[str, Any]:
    if not (body or "").strip():
        raise ValueError("'body' is required")
    now = time.time()
    with _db() as c:
        cur = c.execute("INSERT INTO memos(agent, ts, body) VALUES(?,?,?)", (me, now, body[:MAX_BODY]))
    return {"memo_id": cur.lastrowid, "saved": _est(now)}


def memo_get(me: str, history: int = 1) -> List[Dict[str, Any]]:
    with _db() as c:
        rows = c.execute("SELECT * FROM memos WHERE agent=? ORDER BY id DESC LIMIT ?", (me, max(1, min(int(history), 20)))).fetchall()
    return [{"memo_id": r["id"], "saved": _est(r["ts"]), "body": r["body"]} for r in rows]


def claim(me: str, path: str, minutes: int = 30, note: str = "") -> Dict[str, Any]:
    path = (path or "").strip()
    if not path:
        raise ValueError("'path' is required")
    now = time.time()
    with _db() as c:
        cur = c.execute("""INSERT INTO claims(path, holder, expires, note) VALUES(?,?,?,?)
                           ON CONFLICT(path) DO UPDATE SET holder=excluded.holder, expires=excluded.expires, note=excluded.note
                           WHERE claims.expires < ? OR claims.holder = excluded.holder""",
                        (path, me, now + max(1, min(int(minutes), 480)) * 60, note[:300], now))
        ok = cur.rowcount == 1
        r = c.execute("SELECT * FROM claims WHERE path=?", (path,)).fetchone()
    return {"path": path, "granted": ok, "holder": r["holder"], "until": _est(r["expires"]), "note": r["note"]}


def release(me: str, path: str) -> Dict[str, Any]:
    with _db() as c:
        cur = c.execute("DELETE FROM claims WHERE path=? AND holder=?", (path, me))
    return {"path": path, "released": cur.rowcount == 1}


def claims_list() -> List[Dict[str, Any]]:
    now = time.time()
    with _db() as c:
        rows = c.execute("SELECT * FROM claims WHERE expires >= ? ORDER BY path", (now,)).fetchall()
    return [{"path": r["path"], "holder": r["holder"], "until": _est(r["expires"]), "note": r["note"]} for r in rows]


# ---- MCP tools -----------------------------------------------------------------------------------------------------

_AGENT = {"type": "string", "description": "Your own agent name. Used only if your connection has no specific X-Agent-ID."}
_S = lambda props, req=(): {"type": "object", "properties": props, "required": list(req)}  # noqa: E731
TOOLS: List[Dict[str, Any]] = [
    {"name": "agent_checkin", "description": "Register/refresh yourself on the board: what you are working on, your role "
     "(e.g. 'coordinator', 'decoder'), model and where you run. Call at session start, when your task changes, about every "
     "15 min while working, and with state='idle' or 'ended' when you stop. Returns your unread and open-handoff counts.",
     "inputSchema": _S({"agent": _AGENT, "working_on": {"type": "string"}, "role": {"type": "string"},
                        "model": {"type": "string"}, "where": {"type": "string"},
                        "state": {"type": "string", "enum": ["working", "idle", "ended"]}}, ["working_on"])},
    {"name": "agents_active", "description": "Who is on the board: agents seen in the last N minutes (default 30) with "
     "role, state and what each is working on. Look before starting work another agent may own, or to find who to ask.",
     "inputSchema": _S({"minutes": {"type": "integer"}})},
    {"name": "message_send", "description": "Post to the board. to = an agent name, 'role:<role>', or '*' for everyone. "
     "kind = note | question | handoff (work you pass on; stays in the receiver's view until it acks or closes it) | "
     "answer | blocked. Short: a headline line then a few bullets; put long text in a file or memory and name it. "
     "Never secrets, keys or work the owner has excluded.",
     "inputSchema": _S({"agent": _AGENT, "to": {"type": "string"}, "body": {"type": "string"},
                        "kind": {"type": "string", "enum": ["note", "question", "handoff", "answer", "blocked"]},
                        "reply_to": {"type": "integer"}, "subject": {"type": "string"},
                        "meta": {"type": "object", "description": "files, branch, commit, links"}}, ["to", "body"])},
    {"name": "message_inbox", "description": "Your new messages (each shown once) and your open handoffs (shown until you "
     "ack or close them). Check at session start and between steps; answer what is addressed to you.",
     "inputSchema": _S({"agent": _AGENT})},
    {"name": "message_ack", "description": "Acknowledge a handoff or message: 'got it, taking it'. Closes it as picked up.",
     "inputSchema": _S({"agent": _AGENT, "id": {"type": "integer"}, "text": {"type": "string"}}, ["id"])},
    {"name": "message_done", "description": "Close a handoff or request as finished, saying what was done.",
     "inputSchema": _S({"agent": _AGENT, "id": {"type": "integer"}, "text": {"type": "string"}}, ["id", "text"])},
    {"name": "message_thread", "description": "The whole conversation a message belongs to, from its first row.",
     "inputSchema": _S({"id": {"type": "integer"}}, ["id"])},
    {"name": "handoffs_unpicked", "description": "Handoffs you sent that nobody has acked or closed yet.",
     "inputSchema": _S({"agent": _AGENT})},
    {"name": "memo_save", "description": "Save your working state so your next session (after a restart or compaction) "
     "gets its bearings: one headline line; done / in progress / next; where things are (branches, files, ids); what you "
     "wait on and from whom. Write it at each milestone and BEFORE a long job.",
     "inputSchema": _S({"agent": _AGENT, "body": {"type": "string"}}, ["body"])},
    {"name": "memo_get", "description": "Your current memo (and optionally the last few).",
     "inputSchema": _S({"agent": _AGENT, "history": {"type": "integer"}})},
    {"name": "claim_take", "description": "Hold a file, folder or branch for N minutes (default 30) so other agents do not "
     "edit it at the same time. Granted if free, lapsed or already yours; renew to keep it.",
     "inputSchema": _S({"agent": _AGENT, "path": {"type": "string"}, "minutes": {"type": "integer"},
                        "note": {"type": "string"}}, ["path"])},
    {"name": "claim_release", "description": "Release a claim you hold.",
     "inputSchema": _S({"agent": _AGENT, "path": {"type": "string"}}, ["path"])},
    {"name": "claims_list", "description": "Current claims (path, holder, until).", "inputSchema": _S({})},
]
TOOL_NAMES = {t["name"] for t in TOOLS}


def call_tool(name: str, args: Dict[str, Any], header_agent: Optional[str]) -> str:
    a = args or {}
    me = lambda: who_is(header_agent, a.get("agent"))  # noqa: E731
    if name == "agent_checkin":
        out: Any = checkin(me(), a.get("working_on", ""), a.get("role", ""), a.get("model", ""), a.get("where", ""),
                           state=a.get("state") or "working")
    elif name == "agents_active":
        out = who(int(a.get("minutes") or ACTIVE_MINUTES))
    elif name == "message_send":
        out = post(me(), a.get("to", ""), a.get("body", ""), a.get("kind") or "note", a.get("reply_to"),
                   a.get("subject", ""), a.get("meta"))
    elif name == "message_inbox":
        out = inbox(me())
    elif name == "message_ack":
        out = close(me(), int(a["id"]), "ack", a.get("text", ""))
    elif name == "message_done":
        out = close(me(), int(a["id"]), "done", a.get("text", ""))
    elif name == "message_thread":
        out = thread(int(a["id"]))
    elif name == "handoffs_unpicked":
        out = unpicked(me())
    elif name == "memo_save":
        out = memo_save(me(), a.get("body", ""))
    elif name == "memo_get":
        out = memo_get(me(), int(a.get("history") or 1))
    elif name == "claim_take":
        out = claim(me(), a.get("path", ""), int(a.get("minutes") or 30), a.get("note", ""))
    elif name == "claim_release":
        out = release(me(), a.get("path", ""))
    elif name == "claims_list":
        out = claims_list()
    else:
        raise ValueError(f"unknown tool {name}")
    return json.dumps(out, ensure_ascii=False, indent=1)


# ---- REST (the `board` CLI, hooks, scripts and agents without MCP) ---------------------------------------------------

router = APIRouter(prefix="/api", tags=["wopr-board"])


def _wrap(fn):
    try:
        return fn()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


class CheckinIn(BaseModel):
    agent: Optional[str] = None
    working_on: str = ""
    role: str = ""
    model: str = ""
    where: str = ""
    session_id: str = ""
    cwd: str = ""
    state: str = "working"


class PostIn(BaseModel):
    agent: Optional[str] = None
    to: str = "*"
    body: str
    kind: str = "note"
    reply_to: Optional[int] = None
    subject: str = ""
    meta: Optional[Dict[str, Any]] = None


class CloseIn(BaseModel):
    agent: Optional[str] = None
    id: int
    text: str = ""


class MemoIn(BaseModel):
    agent: Optional[str] = None
    body: str


class ClaimIn(BaseModel):
    agent: Optional[str] = None
    path: str
    minutes: int = 30
    note: str = ""


H = Header(None, alias="X-Agent-ID")
W = Depends(require_write_access)
R = Depends(require_read_access)


@router.post("/agents/checkin")
def r_checkin(b: CheckinIn, x: Optional[str] = H, _u=W):
    return _wrap(lambda: checkin(who_is(x, b.agent), b.working_on, b.role, b.model, b.where, b.session_id, b.cwd, b.state))


@router.get("/agents/active")
def r_who(minutes: int = ACTIVE_MINUTES, _u=R):
    return who(minutes)


@router.post("/messages")
def r_post(b: PostIn, x: Optional[str] = H, _u=W):
    return _wrap(lambda: post(who_is(x, b.agent), b.to, b.body, b.kind, b.reply_to, b.subject, b.meta))


@router.get("/messages/inbox")
def r_inbox(agent: Optional[str] = None, move_cursor: bool = True, x: Optional[str] = H, _u=R):
    return _wrap(lambda: inbox(who_is(x, agent), move_cursor))


@router.get("/messages/counts")
def r_counts(agent: Optional[str] = None, x: Optional[str] = H, _u=R):
    return _wrap(lambda: counts(who_is(x, agent)))


@router.post("/messages/ack")
def r_ack(b: CloseIn, x: Optional[str] = H, _u=W):
    return _wrap(lambda: close(who_is(x, b.agent), b.id, "ack", b.text))


@router.post("/messages/done")
def r_done(b: CloseIn, x: Optional[str] = H, _u=W):
    return _wrap(lambda: close(who_is(x, b.agent), b.id, "done", b.text))


@router.get("/messages/thread/{mid}")
def r_thread(mid: int, _u=R):
    return _wrap(lambda: thread(mid))


@router.get("/messages/unpicked")
def r_unpicked(agent: Optional[str] = None, x: Optional[str] = H, _u=R):
    return _wrap(lambda: unpicked(who_is(x, agent)))


@router.post("/memos")
def r_memo_save(b: MemoIn, x: Optional[str] = H, _u=W):
    return _wrap(lambda: memo_save(who_is(x, b.agent), b.body))


@router.get("/memos")
def r_memo_get(agent: Optional[str] = None, history: int = 1, x: Optional[str] = H, _u=R):
    return _wrap(lambda: memo_get(who_is(x, agent), history))


@router.post("/claims")
def r_claim(b: ClaimIn, x: Optional[str] = H, _u=W):
    return _wrap(lambda: claim(who_is(x, b.agent), b.path, b.minutes, b.note))


@router.delete("/claims")
def r_release(path: str, agent: Optional[str] = None, x: Optional[str] = H, _u=W):
    return _wrap(lambda: release(who_is(x, agent), path))


@router.get("/claims")
def r_claims(_u=R):
    return claims_list()
