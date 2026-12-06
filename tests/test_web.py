"""Dashboard smoke tests against the test database (no LLM)."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from tests.test_seed_and_policy import db

AUTH = ("admin", "test-pass")


@pytest.fixture
def client(monkeypatch):
    from app.config import settings
    object.__setattr__(settings, "admin_password", AUTH[1])
    from app.web.main import app
    with TestClient(app) as c:
        yield c


@pytest.fixture
def pending_refund():
    """A queued refund approval created the same way the guard creates it."""
    from app.agents.guard import _queue_approval
    from app.tools import store
    t = store.get_ticket_by_external("T-0018")  # returned order, full refund expected
    store.reset_ticket(t["id"])
    order = store.get_order(t["order_ref"], t["customer_email"])["orders"][0]
    approval_id, _ = _queue_approval(t["id"], "issue_refund",
                                     {"order_id": order["order_id"], "amount": order["refundable_remaining"],
                                      "reason": "returned"}, "test rule")
    return approval_id, t


@db
def test_requires_login(client):
    r = client.get("/approvals?show=decided", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/login?next=/approvals%3Fshow%3Ddecided"
    # API and wrong Basic credentials get a plain 401, HTMX gets a full-page redirect hint
    assert client.get("/api/kill-switch").status_code == 401
    assert client.get("/", auth=("admin", "wrong"), follow_redirects=False).status_code == 401
    r = client.get("/metrics", headers={"HX-Request": "true"}, follow_redirects=False)
    assert r.status_code == 401 and r.headers["HX-Redirect"] == "/login"


@db
def test_login_page_and_wrong_password(client):
    r = client.get("/login")
    assert r.status_code == 200 and "Sign in" in r.text
    r = client.post("/login", data={"username": "admin", "password": "nope", "next": "/"}, follow_redirects=False)
    assert r.status_code == 401
    assert "Wrong username or password" in r.text
    assert "desk_session" not in r.cookies


@db
def test_login_sets_session_and_logout_clears_it(client):
    r = client.post("/login", data={"username": "admin", "password": AUTH[1], "next": "/metrics"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/metrics"
    assert "httponly" in r.headers["set-cookie"].lower()
    assert client.get("/metrics").status_code == 200  # cookie, no Basic
    assert client.get("/login", follow_redirects=False).status_code == 303  # already signed in
    client.post("/logout", follow_redirects=False)
    assert client.get("/metrics", follow_redirects=False).status_code == 303


@db
def test_forged_or_expired_session_is_rejected(client):
    from app.web.main import SESSION_TTL, _sign_session
    expired = _sign_session(now=time.time() - SESSION_TTL - 60)
    forged = _sign_session().split(".")[0] + "." + "0" * 64
    for cookie in (expired, forged, "garbage"):
        client.cookies.set("desk_session", cookie)
        assert client.get("/", follow_redirects=False).status_code == 303
    client.cookies.clear()


@db
@pytest.mark.parametrize("target", ["//evil.example", "https://evil.example", "/\\evil.example"])
def test_login_never_redirects_off_site(client, target):
    r = client.post("/login", data={"username": "admin", "password": AUTH[1], "next": target},
                    follow_redirects=False)
    assert r.headers["location"] == "/"


@db
@pytest.mark.parametrize("path", ["/", "/?status=new&category=refund&q=LH", "/tickets/T-0001", "/approvals",
                                  "/approvals?show=decided", "/decisions", "/decisions?kind=blocked", "/metrics"])
def test_pages_render(client, path):
    r = client.get(path, auth=AUTH)
    assert r.status_code == 200, r.text[:500]
    assert "Lumen Home" in r.text


@db
def test_unknown_ticket_404(client):
    assert client.get("/tickets/T-9999", auth=AUTH).status_code == 404


@db
def test_approve_executes_and_kill_switch_blocks(client, pending_refund):
    approval_id, ticket = pending_refund
    # kill switch on: approval must not execute
    assert client.post("/api/kill-switch", json={"on": True}, auth=AUTH).json() == {"on": True}
    r = client.post(f"/approvals/{approval_id}/approve", auth=AUTH, headers={"HX-Request": "true"})
    assert "kill switch is ON" in r.text
    assert client.post("/api/kill-switch", json={"on": False}, auth=AUTH).json() == {"on": False}
    r = client.post(f"/approvals/{approval_id}/approve", auth=AUTH, headers={"HX-Request": "true"})
    assert r.status_code == 200 and "executed" in r.text
    from app.db import fetch_one
    assert fetch_one("SELECT status FROM approvals WHERE id = %s", (approval_id,))["status"] == "executed"


@db
def test_reject(client, pending_refund):
    approval_id, _ = pending_refund
    r = client.post(f"/approvals/{approval_id}/reject", data={"note": "not convinced"}, auth=AUTH,
                    headers={"HX-Request": "true"})
    assert "rejected" in r.text


@db
def test_queue_from_inbox(client):
    from app.db import fetch_one
    r = client.post("/tickets/queue", data={"ids": ["T-0002"]}, auth=AUTH, follow_redirects=False)
    assert r.status_code == 303
    assert fetch_one("SELECT status FROM tickets WHERE external_id = 'T-0002'")["status"] == "queued"


def test_summary_markdown_is_escaped_then_rendered():
    from app.web.main import _summary_md
    out = str(_summary_md("Intro <script>x</script>\n- **Refund:** blocked\n- reply queued\nDone."))
    assert "<script>" not in out and "&lt;script&gt;" in out
    assert out == ("<p>Intro &lt;script&gt;x&lt;/script&gt;</p><ul><li><b>Refund:</b> blocked</li>"
                   "<li>reply queued</li></ul><p>Done.</p>")
