import time

from app.security import compute_signature, derive_idempotency_key, verify_signature

BODY = b'{"a":1}'


def sig(secret="s", ts="1000", body=BODY):
    return "sha256=" + compute_signature(secret, ts, body)


def test_valid_signature():
    assert verify_signature("s", BODY, sig(), "1000", now=1000) == (True, "ok")


def test_wrong_secret_and_tampered_body():
    assert verify_signature("s", BODY, sig("other"), "1000", now=1000)[1] == "bad_signature"
    assert verify_signature("s", b'{"a":2}', sig(), "1000", now=1000)[1] == "bad_signature"


def test_replay_window():
    assert verify_signature("s", BODY, sig(), "1000", tolerance=300, now=2000)[1] == "stale_timestamp"


def test_missing_parts_and_ms_timestamp():
    assert verify_signature("s", BODY, None, "1000")[1] == "missing_signature"
    assert verify_signature("s", BODY, sig(), None)[1] == "missing_timestamp"
    ms = str(int(time.time() * 1000))
    assert verify_signature("s", BODY, "sha256=" + compute_signature("s", ms, BODY), ms)[0] is True


def test_idempotency_priority():
    assert derive_idempotency_key({"idempotency-key": "k1"}, {"event_id": "e"}, b"x") == "hdr:k1"
    assert derive_idempotency_key({}, {"event_id": "e9"}, b"x") == "event_id:e9"
    assert derive_idempotency_key({}, {"a": 1}, b"x").startswith("sha256:")
