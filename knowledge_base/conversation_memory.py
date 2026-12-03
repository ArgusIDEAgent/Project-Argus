"""Bounded, repository-owned conversation memory, separate from index generations."""
from concurrent.futures import ThreadPoolExecutor
from collections import OrderedDict
from contextlib import closing
import hashlib
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time

from knowledge_base.storage import RepositoryStorage, checked_path

_WORKER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="codemind-memory")
_PENDING = set()
_LOCK = threading.Lock()
_INIT_LOCK = threading.Lock()
SESSION_RE = re.compile(r"^[a-f0-9]{32}$")


class ChatWindow:
    """Process-local, bounded conversation context; code claims require fresh evidence."""
    _lock = threading.RLock()
    _sessions = OrderedDict()
    _max_sessions = 32

    @classmethod
    def open(cls, repo_id, requested=None):
        if requested is not None and not SESSION_RE.fullmatch(requested):
            raise ValueError("Invalid chat session")
        with cls._lock:
            key = (repo_id, requested) if requested else None
            if key not in cls._sessions:
                requested = secrets.token_hex(16)
                key = (repo_id, requested)
                cls._sessions[key] = {"turns": [], "summary": ""}
            cls._sessions.move_to_end(key)
            while len(cls._sessions) > cls._max_sessions:
                cls._sessions.popitem(last=False)
            return requested

    @classmethod
    def close(cls, repo_id, session_id):
        with cls._lock:
            cls._sessions.pop((repo_id, session_id), None)

    @classmethod
    def context(cls, repo_id, session_id, root, snapshot_id=None):
        with cls._lock:
            state = cls._sessions.get((repo_id, session_id))
            if state is None:
                return {"status": "unavailable", "topics": "", "turn": None}
            turns, summary = list(state["turns"]), state["summary"]
        if not turns:
            return {"status": "not_needed", "topics": "", "turn": None}
        latest = turns[-1]
        canonical_root = Path(root).resolve()
        def current(turn):
            if snapshot_id is not None and turn["snapshot_id"] != snapshot_id:
                return False
            for ref in turn["sources"]:
                try:
                    path = (canonical_root / ref["path"]).resolve(strict=True)
                    if not path.is_relative_to(canonical_root) or hashlib.sha256(path.read_bytes()).hexdigest() != ref["sourceHash"]:
                        return False
                except (OSError, ValueError):
                    return False
            return True
        if not current(latest):
            return {"status": "stale", "topics": "", "turn": None}
        recent = [turn for turn in turns[-4:] if current(turn)]
        topics = " | ".join(filter(None, [summary, *(
            f"Question: {turn['question']} Answer: {turn['answer']}" for turn in recent)]))[-1200:]
        return {"status": "used", "topics": topics, "turn": latest}

    @classmethod
    def record(cls, repo_id, session_id, *, question, answer, redact, snapshot_id=None, sources=(), target=None, intents=()):
        turn = {"question": _short(redact(question), 1000),
                "answer": _short(redact(answer), 500), "snapshot_id": snapshot_id,
                "sources": [{"path": row["path"], "sourceHash": row["sourceHash"]} for row in sources[:25]
                            if row.get("path") and row.get("sourceHash")],
                "target": target, "intents": list(intents)[:3]}
        if not turn["question"]:
            return
        if not turn["sources"] or len(sources) > 25:
            turn["answer"] = ""
            turn["target"] = None
        with cls._lock:
            state = cls._sessions.get((repo_id, session_id))
            if state is None:
                return
            state["turns"].append(turn)
            if len(state["turns"]) > 8:
                old = state["turns"].pop(0)
                state["summary"] = _short(" | ".join(filter(None, [state["summary"], old["question"]])), 1200)


def _short(text, limit):
    return " ".join(text.split())[:limit]


class ConversationMemory:
    def __init__(self, root, repo_id):
        self.storage = RepositoryStorage(root)
        if self.storage.repo_id != repo_id:
            raise ValueError("Repository identity changed")
        self.root = self.storage.root
        self.repo_id = repo_id

    def _connect(self):
        with _INIT_LOCK:
            self.storage.prepare()
            path = checked_path(self.storage.path / "conversation_memory.db")
            if not path.exists():
                try:
                    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    os.close(fd)
                except FileExistsError:
                    pass
            db = sqlite3.connect(path, timeout=2)
            db.execute("PRAGMA busy_timeout=2000")
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
            CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, summary TEXT NOT NULL DEFAULT '', updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS turns(id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, question TEXT NOT NULL,
                outcome TEXT NOT NULL, created REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS turns_session ON turns(session_id,id);
            CREATE TABLE IF NOT EXISTS questions(key TEXT PRIMARY KEY, representative TEXT NOT NULL,
                count INTEGER NOT NULL, used REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS facts(id TEXT PRIMARY KEY, text TEXT NOT NULL, path TEXT NOT NULL,
                source_hash TEXT NOT NULL, updated REAL NOT NULL);
            """)
        return db

    def session(self, requested=None):
        if requested is not None and not SESSION_RE.fullmatch(requested):
            raise ValueError("Invalid memory session")
        with closing(self._connect()) as db, db:
            if requested and db.execute("SELECT 1 FROM sessions WHERE id=?", (requested,)).fetchone():
                return requested
            if requested:
                raise ValueError("Unknown memory session")
            identifier = secrets.token_hex(16)
            db.execute("INSERT INTO sessions(id,updated) VALUES (?,?)", (identifier, time.time()))
            return identifier

    def context(self, session_id):
        if not SESSION_RE.fullmatch(session_id):
            raise ValueError("Invalid memory session")
        with closing(self._connect()) as db:
            row = db.execute("SELECT summary FROM sessions WHERE id=?", (session_id,)).fetchone()
            if row is None:
                raise ValueError("Unknown memory session")
            turns = db.execute("SELECT question,outcome FROM turns WHERE session_id=? ORDER BY id DESC LIMIT 8", (session_id,)).fetchall()
        return {"summary": row[0], "recent": list(reversed(turns))}

    def record(self, session_id, question, outcome):
        if not SESSION_RE.fullmatch(session_id):
            raise ValueError("Invalid memory session")
        question = _short(question, 1000)
        if not question:
            return
        key = hashlib.sha256(question.casefold().encode()).hexdigest()
        now = time.time()
        with closing(self._connect()) as db, db:
            if not db.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone():
                raise ValueError("Unknown memory session")
            db.execute("INSERT INTO turns(session_id,question,outcome,created) VALUES (?,?,?,?)",
                       (session_id, question, _short(outcome, 120), now))
            db.execute("UPDATE sessions SET updated=? WHERE id=?", (now, session_id))
            db.execute("INSERT INTO questions VALUES (?,?,1,?) ON CONFLICT(key) DO UPDATE SET count=count+1,used=excluded.used",
                       (key, question, now))
            needs_compaction = db.execute("SELECT count(*) FROM turns WHERE session_id=?", (session_id,)).fetchone()[0] > 8
        if not needs_compaction:
            return
        with _LOCK:
            if (self.repo_id, session_id) in _PENDING:
                return
            _PENDING.add((self.repo_id, session_id))
        future = _WORKER.submit(self._compact, session_id)
        def finished(_done):
            with _LOCK:
                _PENDING.discard((self.repo_id, session_id))
        future.add_done_callback(finished)

    def _compact(self, session_id):
        """Compress only question topics; never manufacture a factual answer."""
        with closing(self._connect()) as db, db:
            rows = db.execute("SELECT id,question FROM turns WHERE session_id=? ORDER BY id DESC LIMIT -1 OFFSET 8",
                              (session_id,)).fetchall()
            if rows:
                previous = db.execute("SELECT summary FROM sessions WHERE id=?", (session_id,)).fetchone()
                topics = [part for part in (previous[0].split(" | ") if previous else []) if part]
                topics += [_short(question, 100) for _, question in reversed(rows)]
                summary = " | ".join(dict.fromkeys(topics))[-1800:]
                db.execute("UPDATE sessions SET summary=? WHERE id=?", (summary, session_id))
                db.executemany("DELETE FROM turns WHERE id=?", [(row_id,) for row_id, _ in rows])
            db.execute("DELETE FROM sessions WHERE updated<?", (time.time()-30*86400,))
            db.execute("DELETE FROM turns WHERE session_id NOT IN (SELECT id FROM sessions)")
            db.execute("DELETE FROM questions WHERE key NOT IN (SELECT key FROM questions ORDER BY used DESC LIMIT 500)")
            db.execute("DELETE FROM sessions WHERE id NOT IN (SELECT id FROM sessions ORDER BY updated DESC LIMIT 200)")
            db.execute("DELETE FROM turns WHERE session_id NOT IN (SELECT id FROM sessions)")

    def put_fact(self, text, path, source_hash):
        relative = Path(path)
        if relative.is_absolute() or ".." in relative.parts or not text.strip() or len(text) > 500:
            raise ValueError("Invalid memory fact")
        source = (self.root / relative).resolve(strict=True)
        if not source.is_relative_to(self.root) or not source.is_file() or hashlib.sha256(source.read_bytes()).hexdigest() != source_hash:
            raise ValueError("Fact source is stale or outside repository")
        identifier = hashlib.sha256((str(relative)+"\0"+text).encode()).hexdigest()[:32]
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO facts VALUES (?,?,?,?,?)", (identifier, _short(text, 500), str(relative), source_hash, time.time()))
            db.execute("DELETE FROM facts WHERE id NOT IN (SELECT id FROM facts ORDER BY updated DESC LIMIT 200)")
        return identifier

    def facts(self):
        with closing(self._connect()) as db:
            rows = db.execute("SELECT id,text,path,source_hash FROM facts ORDER BY updated DESC LIMIT 100").fetchall()
        result = []
        for identifier, text, path, source_hash in rows:
            try:
                source = (self.root / path).resolve(strict=True)
                current = source.is_relative_to(self.root) and hashlib.sha256(source.read_bytes()).hexdigest() == source_hash
            except OSError:
                current = False
            result.append({"id": identifier, "text": text, "path": path, "current": current})
        return result

    def delete(self, kind, identifier):
        if kind not in ("sessions", "facts"):
            raise ValueError("Invalid memory kind")
        with closing(self._connect()) as db, db:
            db.execute(f"DELETE FROM {kind} WHERE id=?", (identifier,))
            if kind == "sessions":
                db.execute("DELETE FROM turns WHERE session_id=?", (identifier,))

    def clear(self):
        with closing(self._connect()) as db, db:
            for table in ("sessions", "turns", "questions", "facts"):
                db.execute(f"DELETE FROM {table}")

    def overview(self):
        with closing(self._connect()) as db:
            sessions = db.execute("SELECT id,summary,updated FROM sessions ORDER BY updated DESC LIMIT 30").fetchall()
            questions = db.execute("SELECT representative,count FROM questions WHERE count>1 ORDER BY count DESC LIMIT 30").fetchall()
        return {"sessions": [{"id": sid, "summary": summary, "updated": updated} for sid,summary,updated in sessions],
                "repeatedQuestions": [{"question": question, "count": count} for question,count in questions], "facts": self.facts()}
