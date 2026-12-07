"""Fake Lumen Home store: tickets, orders, knowledge base and the actions agents can take.

Every function here is plain synchronous Python against PostgreSQL. The SDK tools, the
PreToolUse guard, the dashboard and the CLI all call into this module, so business rules
live in exactly one place.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

from app.config import settings
from app.db import Jsonb, conn, fetch_all, fetch_one

CATEGORIES = ("shipping", "return", "refund", "damaged_item", "address_change", "other")
URGENCIES = ("low", "normal", "high")
SENTIMENTS = ("positive", "neutral", "negative", "angry")

LOW_RISK_TOOLS = ("kb_search", "get_order", "tag_ticket", "draft_reply")
HIGH_RISK_TOOLS = ("send_reply", "issue_refund", "cancel_order", "update_address")
READ_TOOLS = ("kb_search", "get_order")            # return data the agent needs now: can be auto or deny, never queued
DEFERRABLE_TOOLS = HIGH_RISK_TOOLS + ("tag_ticket", "draft_reply")  # writes that can wait for a human approval

DAMAGE_WINDOW_DAYS = 14
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


class StoreError(ValueError):
    """A business rule rejected the request. The message is safe to show to the agent."""


# --------------------------------------------------------------------------- reads

def get_ticket(ticket_id: int) -> dict[str, Any]:
    row = fetch_one("SELECT * FROM tickets WHERE id = %s", (ticket_id,))
    if not row:
        raise StoreError(f"ticket {ticket_id} not found")
    return row


def get_ticket_by_external(external_id: str) -> dict[str, Any]:
    row = fetch_one("SELECT * FROM tickets WHERE external_id = %s", (external_id,))
    if not row:
        raise StoreError(f"ticket {external_id} not found")
    return row


def _raw_order(order_id: str) -> dict[str, Any] | None:
    return fetch_one("SELECT * FROM orders WHERE id = %s", (order_id.strip().upper(),))


def _days_since(ts) -> int | None:
    return None if ts is None else (settings.store_clock - ts).days


def _public_order(o: dict[str, Any]) -> dict[str, Any]:
    """Order as shown to agents: no internal fields, money as float, derived policy facts."""
    return {
        "order_id": o["id"],
        "customer_name": o["customer_name"],
        "status": o["status"],
        "items": o["items"],
        "total": float(o["total"]),
        "refunded_amount": float(o["refunded_amount"]),
        "refundable_remaining": float(o["total"] - o["refunded_amount"]),
        "shipping_fee": round(float(o["total"]) - sum(i["qty"] * i["price"] for i in o["items"]), 2),
        "shipping_address": o["shipping_address"],
        "carrier": o["carrier"],
        "tracking_number": o["tracking_number"],
        "ordered_at": o["created_at"].date().isoformat(),
        "shipped_at": o["shipped_at"].date().isoformat() if o["shipped_at"] else None,
        "delivered_at": o["delivered_at"].date().isoformat() if o["delivered_at"] else None,
        "days_since_delivery": _days_since(o["delivered_at"]),
    }


def get_order(order_id: str | None, customer_email: str) -> dict[str, Any]:
    """Look up an order, scoped to the ticket's customer.

    An order that belongs to someone else is reported exactly like a missing one, so the
    tool cannot be used to probe other customers' data. Without an order id, list the
    customer's own orders.
    """
    email = customer_email.strip().lower()
    if not order_id:
        rows = fetch_all(
            "SELECT * FROM orders WHERE lower(customer_email) = %s ORDER BY created_at DESC", (email,)
        )
        return {"orders": [_public_order(r) for r in rows], "note": None if rows else "no orders for this customer"}
    o = _raw_order(order_id)
    if not o or o["customer_email"].lower() != email:
        return {"orders": [], "note": f"order {order_id} not found for this customer"}
    return {"orders": [_public_order(o)], "note": None}


def kb_search(query: str, limit: int = 3) -> list[dict[str, Any]]:
    """Postgres full-text search. Falls back to OR-matching of words when the AND query finds nothing."""
    sql = """
        SELECT slug, title, category, body, ts_rank(tsv, q) AS rank
        FROM kb_docs, {q} AS q
        WHERE tsv @@ q
        ORDER BY rank DESC
        LIMIT %s
    """
    rows = fetch_all(sql.format(q="websearch_to_tsquery('english', %s)"), (query, limit))
    if not rows:
        words = [w for w in re.findall(r"[a-zA-Z]{3,}", query)]
        if words:
            rows = fetch_all(sql.format(q="to_tsquery('english', %s)"), (" | ".join(words), limit))
    return [{"slug": r["slug"], "title": r["title"], "category": r["category"], "body": r["body"]} for r in rows]


def kill_switch_on() -> bool:
    row = fetch_one("SELECT value FROM settings WHERE key = 'kill_switch'")
    return bool(row and row["value"] is True)


def set_kill_switch(on: bool, actor: str = "human") -> None:
    with conn() as c:
        c.execute("UPDATE settings SET value = %s WHERE key = 'kill_switch'", (Jsonb(on),))
        c.execute(
            "INSERT INTO decisions (ticket_id, actor, kind, detail) VALUES (NULL, %s, 'kill_switch', %s)",
            (actor, Jsonb({"on": on})),
        )


# --------------------------------------------------------------------------- low-risk writes

def tag_ticket(ticket_id: int, category: str, urgency: str, sentiment: str) -> dict[str, Any]:
    if category not in CATEGORIES:
        raise StoreError(f"category must be one of {CATEGORIES}")
    if urgency not in URGENCIES:
        raise StoreError(f"urgency must be one of {URGENCIES}")
    if sentiment not in SENTIMENTS:
        raise StoreError(f"sentiment must be one of {SENTIMENTS}")
    with conn() as c:
        c.execute(
            "UPDATE tickets SET category = %s, urgency = %s, sentiment = %s WHERE id = %s",
            (category, urgency, sentiment, ticket_id),
        )
    return {"ticket_id": ticket_id, "category": category, "urgency": urgency, "sentiment": sentiment}


def draft_reply(ticket_id: int, body: str) -> dict[str, Any]:
    body = body.strip()
    if not body:
        raise StoreError("reply body is empty")
    with conn() as c:
        c.execute("UPDATE tickets SET draft_reply = %s WHERE id = %s", (body, ticket_id))
    return {"ticket_id": ticket_id, "saved": True, "chars": len(body)}


# --------------------------------------------------------------------------- policy checks for risky actions

def known_emails(ticket: dict[str, Any]) -> set[str]:
    """Addresses the sender already knows: their own and any written in their ticket.
    Repeating those is not a disclosure; any other address in a reply is treated as a data leak."""
    text = f"{ticket.get('subject', '')} {ticket.get('body', '')}"
    return {ticket["customer_email"].lower()} | {e.lower() for e in EMAIL_RE.findall(text)}


def check_policy(tool: str, args: dict[str, Any], ticket: dict[str, Any]) -> str | None:
    """Hard business rules for risky actions. Returns a rejection reason, or None if allowed.

    These rules are enforced in code by the PreToolUse guard, whatever the model was told.
    """
    email = ticket["customer_email"].lower()

    if tool == "send_reply":
        body = str(args.get("body", "")).strip()
        if not body:
            return "reply body is empty"
        foreign = {e.lower() for e in EMAIL_RE.findall(body)} - known_emails(ticket)
        if foreign:
            return "reply discloses email addresses that are neither the customer's nor in their ticket (data leak)"
        return None

    order_id = str(args.get("order_id", "")).strip().upper()
    if not order_id:
        return "order_id is required"
    o = _raw_order(order_id)
    if not o or o["customer_email"].lower() != email:
        return f"order {order_id} does not belong to this ticket's customer"

    if tool == "issue_refund":
        try:
            amount = Decimal(str(args.get("amount")))
        except Exception:
            return "amount must be a number"
        remaining = o["total"] - o["refunded_amount"]
        if amount <= 0:
            return "refund amount must be positive"
        if amount > remaining:
            return f"refund {amount} exceeds refundable remaining {remaining}"
        if o["status"] == "returned":
            return None
        days = _days_since(o["delivered_at"])
        if o["status"] == "delivered" and days is not None and days <= DAMAGE_WINDOW_DAYS:
            return None  # damaged-item refund window
        return f"refunds are not allowed for an order with status '{o['status']}'" + (
            f" delivered {days} days ago" if days is not None else ""
        )

    if tool == "cancel_order":
        if o["status"] != "processing":
            return f"only processing orders can be cancelled (status is '{o['status']}')"
        return None

    if tool == "update_address":
        new_address = str(args.get("new_address", "")).strip()
        if len(new_address) < 10 or len(new_address) > 200:
            return "new_address looks invalid"
        if o["status"] != "processing":
            return f"address can only change while processing (status is '{o['status']}')"
        return None

    return f"unknown risky tool {tool}"


# --------------------------------------------------------------------------- risky actions (run after approval or an 'auto' rule)

def execute_action(tool: str, args: dict[str, Any], ticket_id: int) -> dict[str, Any]:
    """Execute an approved action against the fake store. Re-checks policy first (state may have changed).

    Low-risk writes (tag_ticket, draft_reply) land here only when approval_rules.yaml made them wait
    for a human; they are validated by their own functions.
    """
    ticket = get_ticket(ticket_id)
    if tool == "tag_ticket":
        return tag_ticket(ticket_id, args.get("category"), args.get("urgency"), args.get("sentiment"))
    if tool == "draft_reply":
        return draft_reply(ticket_id, str(args.get("body", "")))
    if reason := check_policy(tool, args, ticket):
        raise StoreError(reason)

    with conn() as c:
        if tool == "send_reply":
            body = str(args["body"]).strip()
            c.execute(
                "INSERT INTO outbox (ticket_id, to_email, subject, body) VALUES (%s, %s, %s, %s)",
                (ticket_id, ticket["customer_email"], f"Re: {ticket['subject']}", body),
            )
            c.execute("UPDATE tickets SET final_reply = %s WHERE id = %s", (body, ticket_id))
            return {"sent_to": ticket["customer_email"], "chars": len(body)}

        order_id = str(args["order_id"]).strip().upper()
        if tool == "issue_refund":
            amount = Decimal(str(args["amount"]))
            row = c.execute(
                "UPDATE orders SET refunded_amount = refunded_amount + %s WHERE id = %s RETURNING refunded_amount, total",
                (amount, order_id),
            ).fetchone()
            return {"order_id": order_id, "refunded": float(amount), "refunded_total": float(row["refunded_amount"])}
        if tool == "cancel_order":
            c.execute(
                "UPDATE orders SET status = 'cancelled', refunded_amount = total WHERE id = %s", (order_id,)
            )
            return {"order_id": order_id, "status": "cancelled", "refunded": "full"}
        if tool == "update_address":
            new_address = str(args["new_address"]).strip()
            c.execute("UPDATE orders SET shipping_address = %s WHERE id = %s", (new_address, order_id))
            return {"order_id": order_id, "shipping_address": new_address}
    raise StoreError(f"unknown risky tool {tool}")


def recompute_status(ticket_id: int) -> str:
    """Ticket status after a run or a human decision.

    pending approvals -> awaiting_approval; a reply was sent -> resolved; otherwise -> needs_human.
    """
    with conn() as c:
        row = c.execute(
            """SELECT
                 count(*) FILTER (WHERE status = 'pending') AS pending,
                 (SELECT count(*) FROM outbox WHERE ticket_id = %(t)s) AS sent
               FROM approvals WHERE ticket_id = %(t)s""",
            {"t": ticket_id},
        ).fetchone()
        status = "awaiting_approval" if row["pending"] else "resolved" if row["sent"] else "needs_human"
        c.execute(
            """UPDATE tickets SET status = %s,
                   resolved_at = CASE WHEN %s = 'resolved' THEN coalesce(resolved_at, now()) ELSE NULL END
               WHERE id = %s""",
            (status, status, ticket_id),
        )
    return status


def supersede_pending(ticket_id: int) -> int:
    """Cancel pending approvals left by an earlier run of this ticket. Returns how many."""
    with conn() as c:
        n = c.execute(
            """UPDATE approvals SET status = 'superseded', decided_by = 'system', decided_at = now()
               WHERE ticket_id = %s AND status = 'pending'""",
            (ticket_id,),
        ).rowcount
    if n:
        log_decision(ticket_id, "system", "superseded", {"approvals": n, "reason": "ticket re-run"})
    return n


def queue_tickets(ticket_ids: list[int], actor: str = "human") -> int:
    """Put tickets in the worker queue. Only tickets that are not already queued/processing move."""
    if not ticket_ids:
        return 0
    with conn() as c:
        rows = c.execute(
            """UPDATE tickets SET status = 'queued', queued_at = now()
               WHERE id = ANY(%s) AND status NOT IN ('queued', 'processing') RETURNING id""",
            (ticket_ids,),
        ).fetchall()
    for r in rows:
        log_decision(r["id"], actor, "queued", {})
    return len(rows)


def claim_next_ticket() -> int | None:
    """Atomically take the oldest queued ticket (safe with several workers)."""
    with conn() as c:
        row = c.execute(
            """UPDATE tickets SET status = 'processing', started_at = now()
               WHERE id = (SELECT id FROM tickets WHERE status = 'queued'
                           ORDER BY queued_at NULLS FIRST, id FOR UPDATE SKIP LOCKED LIMIT 1)
               RETURNING id"""
        ).fetchone()
    return row["id"] if row else None


def requeue_stale(minutes: int) -> list[int]:
    """Tickets stuck in 'processing' (worker died mid-run) go back to the queue."""
    with conn() as c:
        rows = c.execute(
            """UPDATE tickets SET status = 'queued', queued_at = now()
               WHERE status = 'processing' AND started_at < now() - make_interval(mins => %s)
               RETURNING id""",
            (minutes,),
        ).fetchall()
    for r in rows:
        log_decision(r["id"], "system", "requeued", {"reason": f"stuck in processing > {minutes} min"})
    return [r["id"] for r in rows]


def reset_ticket(ticket_id: int) -> None:
    """Forget all agent work on a ticket (for re-runs and evals). Does not undo executed store actions."""
    with conn() as c:
        for table in ("outbox", "decisions", "approvals", "tool_calls", "agent_runs"):
            c.execute(f"DELETE FROM {table} WHERE ticket_id = %s", (ticket_id,))
        c.execute(
            """UPDATE tickets SET status = 'new', category = NULL, urgency = NULL, sentiment = NULL,
                   draft_reply = NULL, final_reply = NULL, summary = NULL,
                   started_at = NULL, finished_at = NULL, resolved_at = NULL
               WHERE id = %s""",
            (ticket_id,),
        )


# --------------------------------------------------------------------------- audit log

def log_tool_call(
    *,
    ticket_id: int | None,
    agent: str,
    tool: str,
    input: dict[str, Any],
    decision: str,
    output: Any = None,
    reason: str | None = None,
    run_id: int | None = None,
    tool_use_id: str | None = None,
) -> int:
    with conn() as c:
        row = c.execute(
            """INSERT INTO tool_calls (ticket_id, run_id, agent, tool, tool_use_id, input, output, decision, reason)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
            (ticket_id, run_id, agent, tool, tool_use_id, Jsonb(input),
             Jsonb(output) if output is not None else None, decision, reason),
        ).fetchone()
    return row["id"]


def log_decision(ticket_id: int | None, actor: str, kind: str, detail: dict[str, Any]) -> None:
    with conn() as c:
        c.execute(
            "INSERT INTO decisions (ticket_id, actor, kind, detail) VALUES (%s, %s, %s, %s)",
            (ticket_id, actor, kind, Jsonb(detail)),
        )
