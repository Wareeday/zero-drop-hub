import time

from tests.conftest import make_ctx

LEAD = {"email": "cto@acme-corp.io", "name": "Sam Lee", "message": "We need a quote for an AI automation project asap"}


def test_rejects_bad_signature_and_stale_and_unknown(ctx):
    assert ctx.post("lead", LEAD, secret="wrong").status_code == 401
    assert ctx.post("lead", LEAD, ts=time.time() - 3600).status_code == 401
    assert ctx.post("nope", LEAD).status_code == 404
    assert ctx.store.stats()["events"]["pending"] == 0


def test_accept_then_dedupe(ctx):
    a = ctx.post("lead", LEAD)
    b = ctx.post("lead", LEAD)  # same body -> same hash key, new timestamp/signature
    assert a.status_code == 202 and a.json()["status"] == "accepted"
    assert b.status_code == 200 and b.json()["status"] == "duplicate"
    assert a.json()["event_id"] == b.json()["event_id"]
    assert ctx.store.stats()["events"]["pending"] == 1


def test_worker_delivers_with_classification(ctx):
    ctx.post("lead", LEAD)
    assert ctx.worker.tick() is True
    call = ctx.net.n8n_calls[0]
    assert call["source"] == "lead" and call["data"]["email"] == LEAD["email"]
    assert call["classification"]["intent"] == "buying" and call["classification"]["score"] >= 70
    assert ctx.store.stats()["events"]["delivered"] == 1
    assert ctx.worker.tick() is False


def test_retry_dead_letter_alert_and_replay(ctx):
    ctx.net.n8n_status = 500
    eid = ctx.post("lead", LEAD).json()["event_id"]
    for _ in range(3):
        assert ctx.worker.tick() is True
    ev = ctx.client.get(f"/admin/events/{eid}", headers=ctx.auth).json()
    assert ev["status"] == "dead" and ev["attempts"] == 3 and "500" in ev["last_error"]
    assert any("dead-lettered" in a["title"] for a in ctx.alerts.history)
    ctx.net.n8n_status = 200  # n8n is back
    assert ctx.client.post("/admin/dead-letter/replay-all", headers=ctx.auth).json()["replayed"] == 1
    assert ctx.worker.tick() is True
    assert ctx.store.stats()["events"] == {"pending": 0, "processing": 0, "delivered": 1, "dead": 0}


def test_backoff_schedules_future_retry():
    c = make_ctx(backoff_base=60.0)
    c.net.n8n_status = 503
    c.post("lead", LEAD)
    assert c.worker.tick() is True
    assert c.worker.tick() is False  # not due yet
    row = c.store.list_events()[0]
    assert row["status"] == "pending" and row["next_attempt_at"] > time.time() + 30


def test_crash_recovery(ctx):
    ctx.post("lead", LEAD)
    ctx.store.claim_next()  # worker "crashes" mid-flight: event stuck in processing
    assert ctx.store.stats()["events"]["processing"] == 1
    assert ctx.store.recover_stuck() == 1
    assert ctx.worker.tick() is True and len(ctx.net.n8n_calls) == 1


def test_admin_requires_key(ctx):
    assert ctx.client.get("/admin/stats").status_code == 401
    assert ctx.client.get("/admin/stats", headers={"X-API-Key": "bad"}).status_code == 401
    assert ctx.client.get("/admin/stats", headers=ctx.auth).status_code == 200
    assert ctx.client.get("/health").json()["status"] == "ok"
