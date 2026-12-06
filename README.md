# Zero-Drop Automation Hub

Self-hosted **n8n + FastAPI** kit that makes webhook automations reliable. Every incoming event is signature-checked, de-duplicated and **written to disk before the sender gets a response**. It is then forwarded to n8n with exponential-backoff retries, a dead-letter queue and instant Slack/email alerts. Three ready-to-import n8n workflows are included.

100% open source. Runs on a laptop or any small VPS with Docker. No paid service is required (the LLM features use Groq's free tier and fall back to rules without it).

```
 Shopify / forms / Zapier / any system
              |  POST /webhooks/{source}   X-Signature (HMAC-SHA256) + X-Timestamp
              v
 +-------------------------- FastAPI hub (public, :8000) --------------------------+
 | 1 verify HMAC + replay window   2 dedupe (idempotency key)   3 persist to SQLite |
 | 4 reply 202 immediately         5 worker: classify (LLM or rules) -> forward     |
 | retry 10s,20s,40s... (jitter) -> dead-letter after N tries -> Slack/email alert  |
 +--------------------------------------+------------------------------------------+
                                        | POST /webhook/<workflow>   (internal network)
                                        v
                      n8n (localhost only)  <----  calls back /internal/* with X-API-Key
          01 CRM lead enrichment | 02 Photo/PDF to listing | 03 Reply + opt-out
```

## What you get

| Piece | What it does |
|---|---|
| HMAC webhook gateway | Constant-time signature check, replay protection (timestamp window), per-source secrets, body size limit |
| Deduplication | `Idempotency-Key` header, payload `event_id`, or SHA-256 of the body. Duplicates return `200 duplicate`, never run twice |
| Zero-drop queue | SQLite (WAL). Event is stored before `202`. A crash mid-delivery is recovered on restart |
| Retry + dead-letter | Exponential backoff with jitter, configurable attempts, one-call replay of dead events |
| LLM classifier | Lead score, support-ticket triage, reply labels. Groq free tier or local Ollama, rules fallback. **Opt-out detection is never left to the LLM** |
| Alerts | Slack incoming webhook + SMTP email, with cooldown so an outage cannot flood you |
| Mini CRM / listing store | Leads and listings saved in the hub, exportable as CSV (formula-injection safe) |
| Outreach safety | Suppression list checked again at send time, replies wait for approval by default, mail is idempotent per event |

## Quick start (about 5 minutes)

Requirements: Docker Desktop (or Docker + Compose) and Python 3 for the helper scripts.

```bash
python scripts/gen_env.py                 # creates .env with random secrets
# optional: put a free Groq key in .env as LLM_API_KEY (console.groq.com)
docker compose up -d --build
```

1. Open **http://localhost:5678**, create the n8n owner account.
2. Import and activate the workflows:
   ```bash
   docker compose exec n8n n8n import:workflow --separate --input=/workflows
   docker compose exec n8n n8n update:workflow --all --active=true
   docker compose restart n8n
   ```
   (Linux/macOS/WSL: `./scripts/import_workflows.sh`.) If the activate command is not available in your n8n version, open each workflow and flip the **Active** switch.
3. In n8n, open workflows 01 to 03, **Settings > Error workflow**, and select `00 Error Alert to Hub`.
4. Send a test event:
   ```bash
   python scripts/send_test_webhook.py lead --twice     # 202 accepted, then 200 duplicate
   python scripts/send_test_webhook.py listing
   python scripts/send_test_webhook.py reply-optout
   python scripts/send_test_webhook.py reply-interested
   ```
5. Look at the results:
   - Hub docs and API: http://localhost:8000/docs (use the `X-API-Key` from `.env`)
   - Leads: `GET /admin/leads`, `/admin/leads.csv`   Listings: `/admin/listings.csv`
   - Draft replies waiting for you: `GET /admin/outbox?status=draft`, approve with `POST /admin/outbox/{id}/send`
   - Sent mail (local Mailpit inbox): http://localhost:8025

**Prove the zero-drop claim:** `docker compose stop n8n`, send an event (still `202`), watch `GET /admin/events` show it `pending` with retries, then `docker compose start n8n` and watch it become `delivered`. Stop n8n for longer than the retry budget and the event lands in `dead`; `POST /admin/dead-letter/replay-all` re-queues it.

## Sending signed webhooks

Signature = `hex(HMAC_SHA256(secret, "<X-Timestamp>.<raw request body>"))`, sent as `X-Signature: sha256=<hex>`. Timestamp is unix seconds; requests older than 5 minutes are rejected.

```python
import hmac, hashlib, time, json, requests
body = json.dumps({"email": "a@b.com", "message": "Need a quote"}).encode()
ts = str(int(time.time()))
sig = hmac.new(SECRET.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
requests.post("https://YOUR_HOST/webhooks/lead", data=body,
              headers={"X-Timestamp": ts, "X-Signature": f"sha256={sig}", "Content-Type": "application/json"})
```

```js
// Node
const sig = crypto.createHmac("sha256", SECRET).update(ts + "." + rawBody).digest("hex");
```

Sources map to n8n webhook paths (`lead`, `listing`, `reply` by default; add more with `N8N_ROUTES=invoice=my-workflow-path`). For a source that cannot sign requests, put a small signer (Cloudflare Worker, Zapier Code step, n8n) in front.

## The three workflows

| File | Webhook path | Flow |
|---|---|---|
| `01_crm_lead_enrichment.json` | `crm-lead-enrichment` | normalise lead, enrich company website (SSRF-safe), save scored lead, alert on hot leads (score 70+). Add your HubSpot / Sheets / Airtable node after *Save Lead* |
| `02_photo_pdf_to_listing.json` | `photo-pdf-to-listing` | `file_url` (PDF, JPG, PNG, WEBP) or `text` becomes a validated listing JSON (title, description, price, condition, tags, bullets). Incomplete ones are flagged for review. CSV export ready for store imports |
| `03_reply_and_optout.json` | `reply-optout` | opt-out / not interested / bounce go to the suppression list. Interested / question get a drafted reply that waits for approval (or sends automatically with `AUTO_SEND_REPLIES=true`) |
| `00_error_alert.json` | n/a | Error Trigger that pushes any n8n failure to Slack/email through the hub |

Payloads: lead `{email, name, company, message}`, listing `{file_url | text, hint}`, reply `{from_email, from_name, subject, body}`.

## Configuration

Everything is in `.env` (see `.env.example`). The ones you will touch: `SLACK_WEBHOOK_URL`, `ALERT_EMAIL_TO`, `SMTP_*` (swap Mailpit for Gmail app password, Brevo, Resend...), `LLM_API_KEY`, `AUTO_SEND_REPLIES`, `MAX_ATTEMPTS`, `BACKOFF_BASE_SEC`.

Local LLM instead of Groq: set `LLM_BASE_URL=http://host.docker.internal:11434/v1`, `LLM_API_KEY=ollama`, and the three model names to models you have pulled in Ollama (use a vision model for photos).

Groq model names change over time. If a call fails, check the current names on Groq's model list and update `LLM_MODEL_*`. The hub keeps working on rules meanwhile.

## Free ways to run it

- **Demo / portfolio:** `docker compose up` on your laptop, then expose only the hub with a free Cloudflare quick tunnel: `cloudflared tunnel --url http://localhost:8000`.
- **Always-on:** any VPS or home server with Docker (an Oracle Cloud Always Free VM works if you can get one). Avoid free hosts that sleep or wipe disk, because the queue lives in the `hub_data` volume.
- Never publish n8n's port 5678. It is bound to `127.0.0.1` on purpose. Only the hub is public.

## Tests

```bash
cd hub && pip install -r requirements-dev.txt && pytest -q      # 24 tests, no network needed
```

Covers signature + replay, dedupe, retry/backoff, dead-letter + alert + replay, crash recovery, opt-out guard against LLM mistakes, suppression at send time, idempotent mail, SSRF blocking, CSV injection, extraction fallback.

## Security notes

- Webhooks: HMAC with constant-time compare, timestamp window, size limit, no secrets in logs. Rotate `WEBHOOK_SECRET` per client with `SOURCE_SECRETS`.
- `/admin` and `/internal` need `X-API-Key`. URL fetching blocks private, loopback and link-local addresses on every redirect hop.
- Docker ports: hub public, n8n and Mailpit localhost only.
- n8n reads `HUB_API_KEY` through `$env` (`N8N_BLOCK_ENV_ACCESS_IN_NODE=false` in compose). Pin `N8N_VERSION` once it works for you.

## Known limits (honest list)

- One hub process by design (SQLite queue, single worker). Handles thousands of events per day comfortably; for multi-instance scale swap `db.py` to Postgres with `SELECT ... FOR UPDATE SKIP LOCKED`.
- Delivery is at-least-once. The hub dedupes inbound events and the outbox dedupes mail, but n8n nodes you add (CRM writes etc.) should be idempotent or keyed on `event_id`.
- Scanned PDFs without a text layer are rejected with a clear error (no OCR included).
- The n8n workflow JSON was written against current n8n node versions (Webhook v2, HTTP Request v4.2, IF v2.2). If your n8n flags a node as outdated, open it once and re-save.
# zero-drop-hub
