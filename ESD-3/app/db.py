"""Shared SQLite database on the /data volume (one file used by all three replicas).

WAL mode + busy_timeout let the replicas read and write concurrently; the UNIQUE
constraint is what preserves the duplicate-prevention rule no matter which replica
receives the write."""
import os
import sqlite3
import threading

from .obs import DATA_DIR, REPLICA_ID

DB_PATH = os.getenv("DB_PATH", os.path.join(DATA_DIR, "attendance.db"))
_local = threading.local()


def conn():
    c = getattr(_local, "conn", None)
    if c is None:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        c = sqlite3.connect(DB_PATH, timeout=5.0, isolation_level=None)
        c.execute("PRAGMA busy_timeout=5000;")
        c.execute("PRAGMA journal_mode=WAL;")
        c.execute("PRAGMA synchronous=NORMAL;")
        c.row_factory = sqlite3.Row
        _local.conn = c
    return c


def init_db():
    c = conn()
    c.execute(
        """CREATE TABLE IF NOT EXISTS attendance (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               student_id TEXT NOT NULL,
               class_date TEXT NOT NULL,
               status TEXT NOT NULL,
               recorded_by TEXT NOT NULL,
               UNIQUE (student_id, class_date))"""
    )
    # Seed read-only test data: 100 students x 10 class dates. INSERT OR IGNORE makes the
    # seeding safe when all three replicas start at the same moment.
    rows = [(f"S{s:03d}", f"2026-09-{d:02d}", "present", "seed")
            for s in range(1, 101) for d in range(1, 11)]
    c.execute("BEGIN IMMEDIATE")
    c.executemany("INSERT OR IGNORE INTO attendance (student_id, class_date, status, recorded_by) "
                  "VALUES (?, ?, ?, ?)", rows)
    c.execute("COMMIT")


def get_attendance(student_id):
    cur = conn().execute(
        "SELECT student_id, class_date, status FROM attendance WHERE student_id = ? ORDER BY class_date",
        (student_id,))
    return [dict(r) for r in cur.fetchall()]


def mark_attendance(student_id, class_date, status):
    """Returns True if created, False if it already existed (duplicate prevented)."""
    try:
        conn().execute(
            "INSERT INTO attendance (student_id, class_date, status, recorded_by) VALUES (?, ?, ?, ?)",
            (student_id, class_date, status, REPLICA_ID))
        return True
    except sqlite3.IntegrityError:
        return False
