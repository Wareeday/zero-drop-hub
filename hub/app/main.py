import csv
import hmac
import io
import json
import logging
from contextlib import asynccontextmanager
from email.utils import parseaddr
from typing import Any, Optional

import httpx
from fastapi import APIRouter, Body, Depends, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response

from .classifier import Classifier
from .config import Settings
from .db import Store
from .extract import ExtractError, enrich_domain, extract_listing
from .llm import LLM
from .notify import Alerts, send_email
from .schemas import (ClassifyIn, DraftIn, EnrichIn, ExtractIn, LeadIn, ListingIn, NotifyIn,
                      SendEmailIn, SuppressIn)
from .security import derive_idempotency_key, verify_signature
from .worker import Worker

log = logging.getLogger("hub")
KEEP_HEADERS = {"content-type", "user-agent", "x-forwarded-for", "idempotency-key", "x-event-id"}


def _safe_cell(v):
    """Neutralise CSV/Excel formula injection in user-supplied text."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


def _csv(rows, columns: dict, filename: str) -> Response:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(columns.keys())
    for r in rows:
        w.writerow([_safe_cell(r.get(src, "")) for src in columns.values()])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def _public_event(row: dict, full=False) -> dict:
    out = {k: row[k] for k in ("id", "source", "status", "attempts", "next_attempt_at", "last_error",
                               "created_at", "delivered_at", "target")}
    out["classification"] = json.loads(row["classification"]) if row["classification"] else None
    if full:
        out["payload"] = json.loads(row["payload"])
        out["headers"] = json.loads(row["headers"])
    return out


def create_app(settings: Optional[Settings] = None, http_client: Optional[httpx.Client] = None) -> FastAPI:
    s = settings or Settings.from_env()
    http = http_client or httpx.Client(timeout=30)
    store = Store(s.db_path)
    llm = LLM(s, http)
    classifier = Classifier(llm, s)
    alerts = Alerts(s, http)
    worker = Worker(s, store, http, classifier, alerts)

    @asynccontextmanager
    async def lifespan(_app):
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        if not s.webhook_secret:
            log.warning("WEBHOOK_SECRET is empty: /webhooks/* will refuse traffic. Run scripts/gen_env.py")
        if not s.hub_api_key:
            log.warning("HUB_API_KEY is empty: /admin and /internal are disabled")
        n = store.recover_stuck()
        if n:
            log.warning("recovered %d event(s) left in 'processing' by a previous crash", n)
        if s.worker_enabled:
            worker.start()
        yield
        worker.stop()

    app = FastAPI(title="Zero-Drop Automation Hub", version="1.0.0", lifespan=lifespan)
    app.state.settings, app.state.store, app.state.worker = s, store, worker
    app.state.alerts, app.state.classifier, app.state.llm = alerts, classifier, llm

    def require_key(x_api_key: Optional[str] = Header(default=None)):
        if not s.hub_api_key:
            raise HTTPException(503, "HUB_API_KEY not configured")
        if not x_api_key or not hmac.compare_digest(x_api_key.encode(), s.hub_api_key.encode()):
            raise HTTPException(401, "invalid_api_key")

    admin = APIRouter(prefix="/admin", dependencies=[Depends(require_key)], tags=["admin"])
    internal = APIRouter(prefix="/internal", dependencies=[Depends(require_key)], tags=["internal (n8n)"])

    # ------------------------------------------------------------------ public
    @app.get("/health", tags=["public"])
    def health():
        worker_ok = (not s.worker_enabled) or worker.is_alive()
        body = {"status": "ok" if worker_ok else "degraded", "worker": worker_ok, "llm": llm.enabled,
                "slack": bool(s.slack_webhook_url), "smtp": bool(s.smtp_host)}
        return JSONResponse(body, status_code=200 if worker_ok else 503)

    @app.post("/webhooks/{source}", tags=["public"])
    async def ingest(source: str, request: Request):
        target = s.n8n_routes.get(source)
        if not target:
            raise HTTPException(404, "unknown_source")
        secret = s.secret_for(source)
        if not secret:
            raise HTTPException(503, "webhook_secret_not_configured")
        body = await request.body()
        if len(body) > s.max_body_bytes:
            raise HTTPException(413, "payload_too_large")
        sig = request.headers.get("x-signature") or request.headers.get("x-hub-signature-256")
        ok, reason = verify_signature(secret, body, sig, request.headers.get("x-timestamp"),
                                      s.timestamp_tolerance, s.require_timestamp)
        if not ok:
            log.warning("rejected webhook source=%s reason=%s", source, reason)
            raise HTTPException(401, reason)
        try:
            payload = json.loads(body)
        except ValueError:
            raise HTTPException(400, "invalid_json")
        key = derive_idempotency_key(request.headers, payload, body)
        hdrs = json.dumps({k: v for k, v in request.headers.items() if k.lower() in KEEP_HEADERS})
        # Persist BEFORE answering: once the sender sees 202, the event survives crashes and n8n outages.
        event_id, created = await run_in_threadpool(
            store.insert_event, source, key, json.dumps(payload, ensure_ascii=False), hdrs, target)
        if created:
            worker.wake.set()
        return JSONResponse({"status": "accepted" if created else "duplicate", "event_id": event_id},
                            status_code=202 if created else 200)

    # ------------------------------------------------------------------- admin
    @admin.get("/stats")
    def stats():
        return {**store.stats(), "recent_alerts": list(alerts.history)[-10:]}

    @admin.get("/events")
    def events(status: Optional[str] = None, source: Optional[str] = None, limit: int = 50):
        return [_public_event(r) for r in store.list_events(status, source, limit)]

    @admin.get("/events/{event_id}")
    def event(event_id: str):
        row = store.get_event(event_id)
        if not row:
            raise HTTPException(404, "not_found")
        return _public_event(row, full=True)

    @admin.post("/events/{event_id}/replay")
    def replay(event_id: str):
        if not store.replay(event_id):
            raise HTTPException(409, "event_not_replayable")
        worker.wake.set()
        return {"status": "queued", "event_id": event_id}

    @admin.post("/dead-letter/replay-all")
    def replay_all():
        n = store.replay_all_dead()
        worker.wake.set()
        return {"replayed": n}

    @admin.get("/leads")
    def leads():
        return store.list_leads()

    @admin.get("/leads.csv")
    def leads_csv():
        cols = {"Email": "email", "Name": "name", "Company": "company", "Score": "score", "Intent": "intent",
                "Urgency": "urgency", "Website": "website", "Site title": "website_title", "Summary": "summary"}
        return _csv(store.list_leads(1000), cols, "leads.csv")

    @admin.get("/listings")
    def listings():
        return store.list_listings()

    @admin.get("/listings.csv")
    def listings_csv():
        rows = store.list_listings(1000)
        for r in rows:
            r["tags_csv"] = ", ".join(r["tags"])
        cols = {"Title": "title", "Description": "description", "Price": "price", "Currency": "currency",
                "Category": "category", "Condition": "condition", "Tags": "tags_csv",
                "Image URL": "image_url", "Source URL": "source_url"}
        return _csv(rows, cols, "listings.csv")

    @admin.get("/suppressions")
    def suppressions():
        return store.list_suppressions()

    @admin.get("/outbox")
    def outbox(status: Optional[str] = None):
        return store.list_outbox(status)

    def _deliver(oid: int) -> dict:
        row = store.get_outbox(oid)
        if not row:
            raise HTTPException(404, "not_found")
        if row["status"] == "sent":
            return row
        if store.is_suppressed(row["to_email"]):  # re-check at send time, always
            store.update_outbox(oid, "blocked_suppressed")
            return store.get_outbox(oid)
        text = row["body"].rstrip() + "\n\n--\n" + s.outreach_footer
        unsub = parseaddr(s.mail_from)[1] or s.mail_from
        try:
            send_email(s, row["to_email"], row["subject"], text,
                       headers={"List-Unsubscribe": f"<mailto:{unsub}?subject=unsubscribe>"})
        except Exception as exc:
            store.update_outbox(oid, "failed", error=str(exc)[:300])
            raise HTTPException(502, f"smtp_failed: {exc}")
        store.update_outbox(oid, "sent")
        return store.get_outbox(oid)

    @admin.post("/outbox/{oid}/send")
    def approve_and_send(oid: int):
        return _deliver(oid)

    # ---------------------------------------------------------------- internal
    @internal.post("/classify")
    def classify(b: ClassifyIn):
        return classifier.classify(b.text, b.task, b.email)

    @internal.post("/enrich-domain")
    def enrich(b: EnrichIn):
        return enrich_domain(http, b.domain)

    @internal.post("/leads")
    def save_lead(b: LeadIn):
        if "@" not in b.email:
            raise HTTPException(422, "invalid_email")
        rec, created = store.upsert_lead(b.model_dump())
        return {"ok": True, "created": created, **rec}

    @internal.post("/extract")
    def extract(b: ExtractIn):
        try:
            return extract_listing(llm, http, text=b.text, file_url=b.file_url, hint=b.hint)
        except ExtractError as exc:
            raise HTTPException(422, str(exc))

    @internal.post("/listings")
    def save_listing(b: ListingIn):
        d = b.model_dump()
        d["needs_review"] = d["price"] is None or len(d["title"]) < 5 or not d["description"]
        lid, created = store.add_listing(d)
        return {"ok": True, "listing_id": lid, "created": created, "needs_review": d["needs_review"],
                "title": d["title"], "price": d["price"]}

    @internal.post("/suppress")
    def suppress(b: SuppressIn):
        if "@" not in b.email:
            raise HTTPException(422, "invalid_email")
        store.suppress(b.email, b.reason, b.source)
        return {"ok": True, "email": b.email.strip().lower(), "reason": b.reason}

    @internal.post("/draft-reply")
    def draft(b: DraftIn):
        return classifier.draft_reply(b.inbound_text, b.label, b.from_name, b.subject)

    @internal.post("/send-email")
    def queue_email(b: SendEmailIn):
        to = b.to.strip().lower()
        if "@" not in to:
            raise HTTPException(422, "invalid_recipient")
        prior = store.find_outbox(b.event_id, to, b.kind)
        if prior:  # n8n retried the whole workflow: never email twice
            return {"status": prior["status"], "outbox_id": prior["id"], "duplicate": True}
        if store.is_suppressed(to):
            oid = store.add_outbox(to, b.subject, b.body, b.kind, "blocked_suppressed", b.event_id)
            return {"status": "blocked_suppressed", "outbox_id": oid}
        if b.kind == "reply" and not s.auto_send_replies:
            oid = store.add_outbox(to, b.subject, b.body, b.kind, "draft", b.event_id)
            alerts.send("Reply draft waiting for approval",
                        f"To: {to}\nSubject: {b.subject}\nApprove: POST /admin/outbox/{oid}/send",
                        level="info", key=f"draft:{oid}")
            return {"status": "draft", "outbox_id": oid}
        oid = store.add_outbox(to, b.subject, b.body, b.kind, "queued", b.event_id)
        row = _deliver(oid)
        return {"status": row["status"], "outbox_id": oid}

    @internal.post("/notify")
    def notify(b: NotifyIn):
        return alerts.send(b.title, b.message, level=b.level, key=f"notify:{b.title}")

    @internal.post("/n8n-error")
    def n8n_error(body: dict[str, Any] = Body(...)):
        wf = (body.get("workflow") or {}).get("name", "unknown workflow")
        ex = body.get("execution") or {}
        err = (ex.get("error") or {}).get("message", "unknown error")
        node = ex.get("lastNodeExecuted", "?")
        return alerts.send(f"n8n workflow failed: {wf}",
                           f"node={node}\nerror={err}\nexecution={ex.get('url') or ex.get('id', '?')}",
                           level="error", key=f"n8n:{wf}")

    app.include_router(admin)
    app.include_router(internal)
    return app
