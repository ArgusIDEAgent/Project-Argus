"""Local-user preferences; never stored in a source repository."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import time

from knowledge_base.storage import checked_path


class PersonalPreferences:
    def __init__(self, runtime):
        self.runtime = checked_path(runtime)

    def _connect(self):
        self.runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.runtime, 0o700)
        path = checked_path(self.runtime / 'preferences.db')
        if not path.exists():
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
            except FileExistsError:
                pass
        db = sqlite3.connect(path, timeout=2)
        db.execute('CREATE TABLE IF NOT EXISTS preferences(id INTEGER PRIMARY KEY, text TEXT NOT NULL UNIQUE, updated REAL NOT NULL)')
        return db

    def list(self):
        if not (self.runtime / 'preferences.db').is_file():
            return []
        with closing(self._connect()) as db:
            return [{'id': row[0], 'text': row[1]} for row in db.execute('SELECT id,text FROM preferences ORDER BY updated DESC LIMIT 20')]

    def add(self, text):
        text = ' '.join(text.split())[:300]
        if not text:
            raise ValueError('Empty preference')
        with closing(self._connect()) as db, db:
            db.execute('INSERT INTO preferences(text,updated) VALUES (?,?) ON CONFLICT(text) DO UPDATE SET updated=excluded.updated', (text, time.time()))
            db.execute('DELETE FROM preferences WHERE id NOT IN (SELECT id FROM preferences ORDER BY updated DESC LIMIT 20)')

    def delete(self, identifier):
        with closing(self._connect()) as db, db:
            db.execute('DELETE FROM preferences WHERE id=?', (identifier,))
