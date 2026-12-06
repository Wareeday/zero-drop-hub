import json
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.security import compute_signature

SECRET, KEY = "test-secret", "test-key"


class FakeNet:
    """Stands in for n8n, Groq and Slack so tests never touch the network."""

    def __init__(self):
        self.n8n_calls, self.n8n_status = [], 200
        self.llm_reply = None  # dict -> returned as chat completion content

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "n8n":
            self.n8n_calls.append(json.loads(request.content))
            return httpx.Response(self.n8n_status, json={"ok": True})
        if request.url.host == "api.groq.com":
            content = json.dumps(self.llm_reply or {})
            return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})
        return httpx.Response(200, json={})


def make_ctx(**overrides):
    net = FakeNet()
    http = httpx.Client(transport=httpx.MockTransport(net))
    cfg = dict(db_path=":memory:", webhook_secret=SECRET, hub_api_key=KEY, worker_enabled=False,
               max_attempts=3, backoff_base=0.0, alert_cooldown=0.0)
    cfg.update(overrides)
    app = create_app(Settings(**cfg), http_client=http)
    client = TestClient(app)

    def post(source, payload, *, ts=None, secret=SECRET, headers=None):
        body = json.dumps(payload).encode()
        ts = str(int(ts if ts is not None else time.time()))
        h = {"X-Timestamp": ts, "X-Signature": "sha256=" + compute_signature(secret, ts, body),
             "Content-Type": "application/json"}
        h.update(headers or {})
        return client.post(f"/webhooks/{source}", content=body, headers=h)

    return SimpleNamespace(app=app, client=client, net=net, post=post, store=app.state.store,
                           worker=app.state.worker, alerts=app.state.alerts, auth={"X-API-Key": KEY})


@pytest.fixture
def ctx():
    return make_ctx()
