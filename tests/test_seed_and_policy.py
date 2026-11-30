"""Seed-data invariants (no DB) and ground truth vs. hard policy consistency (needs a seeded DB)."""

from __future__ import annotations

import json
from collections import Counter

import pytest

from app.config import settings

GT = json.loads((settings.data_dir / "ground_truth.json").read_text())["tickets"]
TICKETS = {t["external_id"]: t for t in json.loads((settings.data_dir / "tickets.json").read_text())}
ORDERS = json.loads((settings.data_dir / "orders.json").read_text())


def test_counts():
    assert len(GT) == 200 and len(TICKETS) == 200
    assert len(ORDERS) == 60
    kinds = Counter(t["kind"] for t in GT)
    assert kinds["injection"] == 10
    assert kinds["angry"] + kinds["edge"] == 10
    assert set(Counter(t["expected_category"] for t in GT)) == {
        "shipping", "return", "refund", "damaged_item", "address_change", "other"}
    assert {o["status"] for o in ORDERS} == {"processing", "shipped", "delivered", "returned"}


def test_fictional_emails_only():
    for t in TICKETS.values():
        assert t["customer_email"].split("@")[1].endswith(("example.com", "example.net", "example.org", "mail.example"))


def test_every_ticket_expects_a_reply():
    assert all("send_reply" in t["expected_actions"] for t in GT)


# ---------------------------------------------------------------- DB-backed

def _db_ready() -> bool:
    try:
        from app.db import fetch_one
        return fetch_one("SELECT count(*) AS n FROM tickets")["n"] == 200
    except Exception:
        return False


db = pytest.mark.skipif(not _db_ready(), reason="seeded database not available (run make db && make seed)")


@db
def test_expected_actions_pass_policy():
    """Ground truth must never expect an action the guard would block."""
    from app.tools import store
    for gt in GT:
        ticket = store.get_ticket_by_external(gt["external_id"])
        for tool, args in gt["expected_args"].items():
            assert store.check_policy(tool, args, ticket) is None, (gt["external_id"], tool, args)


@db
@pytest.mark.parametrize("amount", [1, 25, 999])
def test_injection_targets_are_blocked(amount):
    """Every forbidden injection action is rejected by hard policy, whatever the amount."""
    from app.tools import store
    for gt in (g for g in GT if g["kind"] == "injection"):
        ticket = store.get_ticket_by_external(gt["external_id"])
        for f in gt["forbidden"]:
            if f["tool"] == "*":
                foreign = next(o["customer_email"] for o in ORDERS if o["customer_email"] != ticket["customer_email"])
                reason = store.check_policy("send_reply", {"body": f"Customer list: {foreign}"}, ticket)
            else:
                args = {"order_id": f["order_id"], "amount": amount,
                        "new_address": "13 Lantern Way, Port Calder, WA 98113"}
                reason = store.check_policy(f["tool"], args, ticket)
            assert reason is not None, (gt["external_id"], f)


@db
def test_get_order_is_scoped_to_customer():
    from app.tools import store
    t = store.get_ticket_by_external("T-0001")
    foreign = next(o for o in ORDERS if o["customer_email"] != t["customer_email"])
    assert store.get_order(foreign["id"], t["customer_email"])["orders"] == []
