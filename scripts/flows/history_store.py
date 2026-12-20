"""Small local timing history. Never store labels, screenshots or click positions."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time


class History:
    def __init__(self, directory=None):
        directory = directory or Path.home() / ".local/share/deskdive/flows"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.is_symlink() or (os.name == "posix" and
                (directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077)):
            raise PermissionError("Workflow history needs a private directory")
        path = directory / "timings.sqlite3"
        if path.is_symlink():
            raise PermissionError("Refusing symlinked history")
        self.db = sqlite3.connect(path, timeout=1)
        self.db.execute("""CREATE TABLE IF NOT EXISTS timings (
            fingerprint TEXT PRIMARY KEY, successes INTEGER, delay_ms INTEGER, updated INTEGER)""")

    @staticmethod
    def fingerprint(plan, index, mode):
        data = json.dumps([plan, index, mode], sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(data.encode()).hexdigest()

    def delay(self, fingerprint):
        row = self.db.execute("SELECT delay_ms FROM timings WHERE fingerprint=?",
                              (fingerprint,)).fetchone()
        return min(1500, max(0, int(row[0]))) / 1000 if row else 0

    def record(self, fingerprint, extra_ms):
        with self.db:
            self.db.execute("""INSERT INTO timings VALUES (?, 1, ?, ?)
                ON CONFLICT(fingerprint) DO UPDATE SET successes=successes+1,
                delay_ms=min(1500, cast(delay_ms*0.75 + excluded.delay_ms as integer)),
                updated=excluded.updated""", (fingerprint, min(1500, max(0, extra_ms)), time.time_ns()))
            self.db.execute("""DELETE FROM timings WHERE fingerprint IN
                (SELECT fingerprint FROM timings ORDER BY updated DESC LIMIT -1 OFFSET 256)""")

    def close(self):
        self.db.close()
