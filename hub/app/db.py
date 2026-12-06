"""SQLite persistence: the durable event queue (zero-drop core), plus leads, listings, suppressions, outbox."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  id TEXT PRIMARY KEY,
  source TEXT NOT NULL,
  idempotency_key TEXT NOT NULL,
  payload TEXT NOT NULL,
  headers TEXT NOT NULL DEFAULT '{}',
  target TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at REAL NOT NULL,
  last_error TEXT,
  classification TEXT,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  delivered_at REAL,
  UNIQUE (source, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_events_due ON events (status, next_attempt_at);

CREATE TABLE IF NOT EXISTS leads (
  email TEXT PRIMARY KEY, name TEXT, company TEXT, phone TEXT, website TEXT, domain TEXT,
  is_free_mail INTEGER DEFAULT 0, website_title TEXT, website_description TEXT, message TEXT,
  score INTEGER DEFAULT 0, intent TEXT, urgency TEXT, summary TEXT, event_id TEXT,
  created_at REAL, updated_at REAL
);

CREATE TABLE IF NOT EXISTS listings (
  id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT UNIQUE, title TEXT, description TEXT,
  price REAL, currency TEXT, category TEXT, condition TEXT, tags TEXT, bullet_points TEXT,
  attributes TEXT, image_url TEXT, source_url TEXT, needs_review INTEGER DEFAULT 0,
  method TEXT, created_at REAL
);

CREATE TABLE IF NOT EXISTS suppressions (
  email TEXT PRIMARY KEY, reason TEXT, source TEXT, created_at REAL
);

CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT, to_email TEXT, subject TEXT, body TEXT, kind TEXT,
  status TEXT, error TEXT, event_id TEXT, created_at REAL, sent_at REAL
);
CREATE INDEX IF NOT EXISTS idx_outbox_event ON outbox (event_id, to_email, kind);
"""

LEAD_COLS = ["name", "company", "phone", "website", "domain", "is_free_mail", "website_title",
             "website_description", "message", "score", "intent", "urgency", "summary", "event_id"]


class Store:
    def __init__(self, path: str):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA busy_timeout=5000")
            self.conn.executescript(SCHEMA)

    # ---- low-level helpers -------------------------------------------------
    def _x(self, sql, params=()):
        with self.lock:
            cur = self.conn.execute(sql, params)
            return cur.rowcount, cur.lastrowid

    def _q(self, sql, params=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def _one(self, sql, params=()):
        rows = self._q(sql, params)
        return rows[0] if rows else None

    # ---- events (the queue) ------------------------------------------------
    def insert_event(self, source, key, payload_json, headers_json, target):
        """Returns (event_id, created). created=False means duplicate (same source + idempotency key)."""
        eid, now = uuid.uuid4().hex, time.time()
        try:
            self._x(
                "INSERT INTO events (id, source, idempotency_key, payload, headers, target, status,"
                " attempts, next_attempt_at, created_at, updated_at) VALUES (?,?,?,?,?,?,'pending',0,?,?,?)",
                (eid, source, key, payload_json, headers_json, target, now, now, now),
            )
            return eid, True
        except sqlite3.IntegrityError:
            row = self._one("SELECT id FROM events WHERE source=? AND idempotency_key=?", (source, key))
            return row["id"], False

    def claim_next(self):
        with self.lock:
            row = self.conn.execute(
                "SELECT * FROM events WHERE status='pending' AND next_attempt_at<=? "
                "ORDER BY next_attempt_at, created_at LIMIT 1", (time.time(),)).fetchone()
            if not row:
                return None
            self.conn.execute("UPDATE events SET status='processing', updated_at=? WHERE id=?",
                              (time.time(), row["id"]))
            return dict(row)

    def mark_delivered(self, eid, attempts):
        now = time.time()
        self._x("UPDATE events SET status='delivered', attempts=?, last_error=NULL, delivered_at=?, "
                "updated_at=? WHERE id=?", (attempts, now, now, eid))

    def schedule_retry(self, eid, attempts, delay, error):
        now = time.time()
        self._x("UPDATE events SET status='pending', attempts=?, next_attempt_at=?, last_error=?, "
                "updated_at=? WHERE id=?", (attempts, now + delay, error, now, eid))

    def mark_dead(self, eid, attempts, error):
        self._x("UPDATE events SET status='dead', attempts=?, last_error=?, updated_at=? WHERE id=?",
                (attempts, error, time.time(), eid))

    def save_classification(self, eid, cls):
        self._x("UPDATE events SET classification=? WHERE id=?", (json.dumps(cls), eid))

    def recover_stuck(self) -> int:
        """After a crash, anything left in 'processing' goes back to 'pending' (at-least-once delivery)."""
        n, _ = self._x("UPDATE events SET status='pending', updated_at=? WHERE status='processing'",
                       (time.time(),))
        return n

    def replay(self, eid) -> bool:
        n, _ = self._x("UPDATE events SET status='pending', attempts=0, next_attempt_at=?, updated_at=? "
                       "WHERE id=? AND status IN ('dead','delivered','pending')",
                       (time.time(), time.time(), eid))
        return n > 0

    def replay_all_dead(self) -> int:
        n, _ = self._x("UPDATE events SET status='pending', attempts=0, next_attempt_at=?, updated_at=? "
                       "WHERE status='dead'", (time.time(), time.time()))
        return n

    def get_event(self, eid):
        return self._one("SELECT * FROM events WHERE id=?", (eid,))

    def list_events(self, status=None, source=None, limit=50):
        sql, params = "SELECT * FROM events WHERE 1=1", []
        if status:
            sql += " AND status=?"; params.append(status)
        if source:
            sql += " AND source=?"; params.append(source)
        sql += " ORDER BY created_at DESC LIMIT ?"; params.append(max(1, min(limit, 500)))
        return self._q(sql, params)

    def purge(self, retention_days) -> int:
        cutoff = time.time() - retention_days * 86400
        n, _ = self._x("DELETE FROM events WHERE status='delivered' AND delivered_at<?", (cutoff,))
        return n

    def stats(self):
        ev = {r["status"]: r["n"] for r in self._q("SELECT status, COUNT(*) n FROM events GROUP BY status")}
        for k in ("pending", "processing", "delivered", "dead"):
            ev.setdefault(k, 0)
        ob = {r["status"]: r["n"] for r in self._q("SELECT status, COUNT(*) n FROM outbox GROUP BY status")}
        one = lambda t: self._one(f"SELECT COUNT(*) n FROM {t}")["n"]  # noqa: E731
        return {"events": ev, "outbox": ob, "leads": one("leads"), "listings": one("listings"),
                "suppressed": one("suppressions")}

    # ---- leads -------------------------------------------------------------
    def upsert_lead(self, d):
        email, now = d["email"].strip().lower(), time.time()
        cur = self._one("SELECT * FROM leads WHERE email=?", (email,))
        rec = dict(cur) if cur else {}
        for c in LEAD_COLS:
            v = d.get(c)
            if v not in (None, ""):
                rec[c] = int(v) if c == "is_free_mail" else v
            else:
                rec.setdefault(c, 0 if c in ("score", "is_free_mail") else "")
        rec.update(email=email, created_at=cur["created_at"] if cur else now, updated_at=now)
        cols = ["email"] + LEAD_COLS + ["created_at", "updated_at"]
        self._x(f"INSERT OR REPLACE INTO leads ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                [rec[c] for c in cols])
        return rec, cur is None

    def list_leads(self, limit=200):
        return self._q("SELECT * FROM leads ORDER BY score DESC, updated_at DESC LIMIT ?", (limit,))

    # ---- listings ----------------------------------------------------------
    def add_listing(self, d):
        ev = d.get("event_id") or None
        if ev:
            row = self._one("SELECT id FROM listings WHERE event_id=?", (ev,))
            if row:
                return row["id"], False
        _, rid = self._x(
            "INSERT INTO listings (event_id,title,description,price,currency,category,condition,tags,"
            "bullet_points,attributes,image_url,source_url,needs_review,method,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ev, d.get("title", ""), d.get("description", ""), d.get("price"), d.get("currency", "USD"),
             d.get("category", ""), d.get("condition", "unknown"), json.dumps(d.get("tags", [])),
             json.dumps(d.get("bullet_points", [])), json.dumps(d.get("attributes", {})),
             d.get("image_url", ""), d.get("source_url", ""), int(bool(d.get("needs_review"))),
             d.get("method", ""), time.time()))
        return rid, True

    def list_listings(self, limit=200):
        rows = self._q("SELECT * FROM listings ORDER BY id DESC LIMIT ?", (limit,))
        for r in rows:
            for k in ("tags", "bullet_points", "attributes"):
                r[k] = json.loads(r[k] or ("{}" if k == "attributes" else "[]"))
        return rows

    # ---- suppressions ------------------------------------------------------
    def suppress(self, email, reason="opt_out", source=""):
        self._x("INSERT OR REPLACE INTO suppressions (email, reason, source, created_at) VALUES (?,?,?,?)",
                (email.strip().lower(), reason, source, time.time()))

    def is_suppressed(self, email) -> bool:
        return self._one("SELECT 1 x FROM suppressions WHERE email=?", (email.strip().lower(),)) is not None

    def list_suppressions(self):
        return self._q("SELECT * FROM suppressions ORDER BY created_at DESC")

    # ---- outbox ------------------------------------------------------------
    def add_outbox(self, to, subject, body, kind, status, event_id="", error=None):
        _, oid = self._x("INSERT INTO outbox (to_email,subject,body,kind,status,error,event_id,created_at) "
                         "VALUES (?,?,?,?,?,?,?,?)",
                         (to, subject, body, kind, status, error, event_id or "", time.time()))
        return oid

    def update_outbox(self, oid, status, error=None):
        self._x("UPDATE outbox SET status=?, error=?, sent_at=? WHERE id=?",
                (status, error, time.time() if status == "sent" else None, oid))

    def get_outbox(self, oid):
        return self._one("SELECT * FROM outbox WHERE id=?", (oid,))

    def find_outbox(self, event_id, to, kind):
        """Idempotency for outbound mail: same event + recipient + kind is never created twice."""
        if not event_id:
            return None
        return self._one("SELECT * FROM outbox WHERE event_id=? AND to_email=? AND kind=? "
                         "AND status IN ('sent','draft','queued','blocked_suppressed') ORDER BY id DESC LIMIT 1",
                         (event_id, to, kind))

    def list_outbox(self, status=None, limit=100):
        if status:
            return self._q("SELECT * FROM outbox WHERE status=? ORDER BY id DESC LIMIT ?", (status, limit))
        return self._q("SELECT * FROM outbox ORDER BY id DESC LIMIT ?", (limit,))
