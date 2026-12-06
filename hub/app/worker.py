"""Delivery worker: claims durable events, forwards them to n8n, retries with backoff, dead-letters + alerts."""
from __future__ import annotations

import json
import logging
import random
import threading
import time

from .classifier import classify_task_for, payload_text

log = logging.getLogger("hub.worker")


class DeliveryError(Exception):
    pass


class Worker(threading.Thread):
    def __init__(self, settings, store, http, classifier, alerts):
        super().__init__(daemon=True, name="delivery-worker")
        self.s, self.store, self.http, self.classifier, self.alerts = settings, store, http, classifier, alerts
        self.wake = threading.Event()
        self._stop_evt = threading.Event()
        self._last_purge = 0.0

    def run(self):
        while not self._stop_evt.is_set():
            try:
                did = self.tick()
            except Exception:
                log.exception("worker tick crashed")
                did = False
            if not did:
                self.wake.wait(self.s.worker_poll)
                self.wake.clear()
            self._maybe_purge()

    def stop(self):
        self._stop_evt.set()
        self.wake.set()

    def tick(self) -> bool:
        ev = self.store.claim_next()
        if not ev:
            return False
        self.process(ev)
        return True

    def process(self, ev: dict):
        attempts = ev["attempts"] + 1
        try:
            payload = json.loads(ev["payload"])
            cls = json.loads(ev["classification"]) if ev["classification"] else None
            if cls is None:
                task = classify_task_for(ev["source"])
                if task:
                    email = payload.get("email") or payload.get("from_email") or "" if isinstance(payload, dict) else ""
                    cls = self.classifier.classify(payload_text(payload), task, email=str(email))
                    self.store.save_classification(ev["id"], cls)
            envelope = {
                "event_id": ev["id"], "source": ev["source"], "attempt": attempts,
                "received_at": ev["created_at"], "classification": cls, "data": payload,
            }
            url = f"{self.s.n8n_base_url.rstrip('/')}/webhook/{ev['target']}"
            r = self.http.post(url, json=envelope, timeout=self.s.forward_timeout)
            if not 200 <= r.status_code < 300:
                raise DeliveryError(f"n8n returned HTTP {r.status_code}: {r.text[:200]}")
        except Exception as exc:
            self._fail(ev, attempts, exc)
        else:
            self.store.mark_delivered(ev["id"], attempts)

    def _fail(self, ev, attempts, exc):
        msg = f"{type(exc).__name__}: {exc}"[:500]
        if attempts >= self.s.max_attempts:
            self.store.mark_dead(ev["id"], attempts, msg)
            dead = self.store.stats()["events"]["dead"]
            self.alerts.send(
                f"Event dead-lettered ({ev['source']})",
                f"event_id={ev['id']}\nattempts={attempts}\nerror={msg}\n"
                f"Dead-letter queue now holds {dead} event(s).\nReplay: POST /admin/events/{ev['id']}/replay",
                level="error", key=f"dead:{ev['source']}")
        else:
            delay = min(self.s.backoff_max, self.s.backoff_base * 2 ** (attempts - 1)) * random.uniform(0.8, 1.2)
            self.store.schedule_retry(ev["id"], attempts, delay, msg)
            log.warning("event %s failed (attempt %d/%d), retry in %.0fs: %s",
                        ev["id"], attempts, self.s.max_attempts, delay, msg)

    def _maybe_purge(self):
        if time.time() - self._last_purge > 3600:
            self._last_purge = time.time()
            try:
                self.store.purge(self.s.retention_days)
            except Exception:
                log.exception("purge failed")
