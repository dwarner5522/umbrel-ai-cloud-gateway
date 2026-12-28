"""Everything the app remembers, in one SQLite file. Prompts and answers are never stored."""
import json
import os
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS clients (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, key TEXT NOT NULL UNIQUE, cloud INTEGER NOT NULL, used REAL);
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY, time REAL NOT NULL, client TEXT NOT NULL,
    route TEXT NOT NULL,            -- local, cloud
    state TEXT NOT NULL,            -- open, done, failed
    reason TEXT, service TEXT, model TEXT, tokens_in INTEGER, tokens_out INTEGER,
    cost REAL NOT NULL DEFAULT 0,   -- US dollars; while open, the most it can cost
    note TEXT);
CREATE INDEX IF NOT EXISTS by_time ON requests (time);
"""
DAY = 86400


class Store:
    def __init__(self, folder):
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, "gateway.db")
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))  # it holds the API keys
        os.chmod(path, 0o600)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        # A request cut off by a restart keeps its highest possible cost: what the service billed is unknown
        self.run("UPDATE requests SET state = 'failed', note = 'The app restarted' WHERE state = 'open'")

    def run(self, sql, *values):
        with self.lock:
            return self.db.execute(sql, values)

    def rows(self, sql, *values):
        with self.lock:
            return [dict(row) for row in self.db.execute(sql, values)]

    def one(self, sql, *values):
        return next(iter(self.rows(sql, *values)), None)

    def get(self, name, default=None):
        row = self.one("SELECT value FROM settings WHERE name = ?", name)
        return json.loads(row["value"]) if row else default

    def set(self, name, value):
        self.run("INSERT OR REPLACE INTO settings VALUES (?, ?)", name, json.dumps(value))

    def insert(self, table, **values):
        return self.run(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({','.join('?' * len(values))})",
                        *values.values()).lastrowid

    def update(self, table, row_id, **values):
        self.run(f"UPDATE {table} SET {', '.join(f'{n} = ?' for n in values)} WHERE id = ?", *values.values(), row_id)

    def spent(self, days):
        return self.one("SELECT TOTAL(cost) AS total FROM requests WHERE time >= ?", time.time() - days * DAY)["total"]

    def count(self, route, days):
        return self.one("SELECT COUNT(*) AS n FROM requests WHERE route = ? AND time >= ?", route, time.time() - days * DAY)["n"]

    def prune(self):
        self.run("DELETE FROM requests WHERE time < ?", time.time() - 90 * DAY)
