"""Bot account classification (installer/accounts.py)."""
from accounts import classify


def test_ok():
    assert classify(200, {"user_id": "@r:x"})[0] is True


def test_wrong_password_is_credentials():
    ok, kind, _msg = classify(403, {"errcode": "M_FORBIDDEN", "error": "Invalid password"})
    assert ok is False and kind == "credentials"


def test_rate_limit_is_ratelimit():
    ok, kind, _msg = classify(429, {"errcode": "M_LIMIT_EXCEEDED"})
    assert ok is False and kind == "ratelimit"


def test_transport_failure():
    ok, kind, _msg = classify(0, "")
    assert ok is False and kind == "transport"


def test_unknown_error_is_other():
    ok, kind, _msg = classify(500, {"errcode": "M_UNKNOWN", "error": "boom"})
    assert ok is False and kind == "other"
