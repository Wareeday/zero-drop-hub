from tests.conftest import make_ctx


def post(c, path, body):
    return c.client.post(path, json=body, headers=c.auth)


def test_reply_classification_rules(ctx):
    cases = {
        "Please unsubscribe me from this list": "opt_out",
        "Not interested, thanks": "not_interested",
        "Sounds good, can you send more details?": "interested",
        "I am out of office until Monday": "out_of_office",
        "What does this cost?": "question",
    }
    for text, want in cases.items():
        got = post(ctx, "/internal/classify", {"text": text, "task": "reply"}).json()
        assert got["label"] == want, (text, got)


def test_llm_cannot_override_optout():
    c = make_ctx(llm_api_key="k")
    c.net.llm_reply = {"label": "interested", "summary": "wants to talk"}
    got = post(c, "/internal/classify", {"text": "Great, but please remove me from your list", "task": "reply"}).json()
    assert got["label"] == "opt_out" and got["method"].endswith("+guard")


def test_llm_path_validates_output():
    c = make_ctx(llm_api_key="k")
    c.net.llm_reply = {"category": "bug", "priority": "urgent", "sentiment": "negative", "summary": "site down"}
    got = post(c, "/internal/classify", {"text": "checkout is down", "task": "ticket"}).json()
    assert got["method"] == "llm" and got["priority"] == "urgent"
    c.net.llm_reply = {"category": "not-a-category"}  # invalid -> falls back to rules
    assert post(c, "/internal/classify", {"text": "password reset please", "task": "ticket"}).json()["method"] == "rules"


def test_suppression_blocks_email(ctx):
    post(ctx, "/internal/suppress", {"email": "Bob@Example.com", "reason": "opt_out"})
    r = post(ctx, "/internal/send-email", {"to": "bob@example.com", "subject": "Hi", "body": "x", "event_id": "e1"})
    assert r.json()["status"] == "blocked_suppressed"


def test_reply_needs_approval_then_sends_once(ctx, monkeypatch):
    sent = []
    monkeypatch.setattr("app.main.send_email", lambda s, to, subj, body, headers=None: sent.append((to, body, headers)))
    body = {"to": "lead@acme.io", "subject": "Re: hi", "body": "Thanks!", "event_id": "e2"}
    r = post(ctx, "/internal/send-email", body).json()
    assert r["status"] == "draft" and not sent  # AUTO_SEND_REPLIES defaults to false
    again = post(ctx, "/internal/send-email", body).json()
    assert again["duplicate"] is True and again["outbox_id"] == r["outbox_id"]
    out = ctx.client.post(f"/admin/outbox/{r['outbox_id']}/send", headers=ctx.auth).json()
    assert out["status"] == "sent" and len(sent) == 1
    assert "unsubscribe" in sent[0][1].lower() and "List-Unsubscribe" in sent[0][2]


def test_suppressed_after_draft_is_still_blocked(ctx, monkeypatch):
    sent = []
    monkeypatch.setattr("app.main.send_email", lambda *a, **k: sent.append(1))
    r = post(ctx, "/internal/send-email", {"to": "x@y.com", "subject": "s", "body": "b", "event_id": "e3"}).json()
    post(ctx, "/internal/suppress", {"email": "x@y.com", "reason": "opt_out"})
    out = ctx.client.post(f"/admin/outbox/{r['outbox_id']}/send", headers=ctx.auth).json()
    assert out["status"] == "blocked_suppressed" and not sent


def test_auto_send_mode(monkeypatch):
    c = make_ctx(auto_send_replies=True)
    sent = []
    monkeypatch.setattr("app.main.send_email", lambda *a, **k: sent.append(1))
    r = post(c, "/internal/send-email", {"to": "a@b.com", "subject": "s", "body": "b", "event_id": "e4"}).json()
    assert r["status"] == "sent" and len(sent) == 1


def test_ssrf_blocked(ctx):
    for url in ("http://127.0.0.1/x.pdf", "http://localhost/a", "http://169.254.169.254/latest/meta-data", "file:///etc/passwd"):
        r = post(ctx, "/internal/extract", {"file_url": url})
        assert r.status_code == 422, url
    assert post(ctx, "/internal/enrich-domain", {"domain": "hub"}).json()["reachable"] is False


def test_heuristic_listing_extraction_and_save(ctx):
    text = "Vintage Leather Messenger Bag\nGenuine leather, gently used, fits 15 inch laptop.\nPrice: $89.50"
    x = post(ctx, "/internal/extract", {"text": text}).json()
    assert x["title"] == "Vintage Leather Messenger Bag" and x["price"] == 89.5 and x["condition"] == "used"
    saved = post(ctx, "/internal/listings", {**x, "event_id": "ev-1"}).json()
    assert saved["created"] is True and saved["needs_review"] is False
    assert post(ctx, "/internal/listings", {**x, "event_id": "ev-1"}).json()["created"] is False  # idempotent
    assert ctx.client.get("/admin/listings.csv", headers=ctx.auth).text.splitlines()[0].startswith("Title,")


def test_leads_upsert_and_csv_injection_guard(ctx):
    a = post(ctx, "/internal/leads", {"email": "A@Corp.io", "name": "=HYPERLINK(\"http://evil\")", "score": 80}).json()
    b = post(ctx, "/internal/leads", {"email": "a@corp.io", "company": "Corp", "score": 90}).json()
    assert a["created"] is True and b["created"] is False and b["name"].startswith("=")  # merged, not wiped
    assert ctx.store.stats()["leads"] == 1
    csv_text = ctx.client.get("/admin/leads.csv", headers=ctx.auth).text
    assert "'=HYPERLINK" in csv_text


def test_draft_reply_has_no_long_dashes(ctx):
    d = post(ctx, "/internal/draft-reply", {"inbound_text": "send details", "label": "interested", "from_name": "Sam Lee", "subject": "hello"}).json()
    assert d["subject"] == "Re: hello" and "Sam" in d["body"] and "\u2014" not in d["body"] and "\u2013" not in d["body"]


def test_n8n_error_alert(ctx):
    r = post(ctx, "/internal/n8n-error", {"workflow": {"name": "WF1"}, "execution": {"error": {"message": "boom"}, "lastNodeExecuted": "HTTP"}})
    assert r.status_code == 200 and any("WF1" in a["title"] for a in ctx.alerts.history)
