"""Read models for the dashboard (plain SQL). Metrics are reused by the eval report."""

from __future__ import annotations

from typing import Any

from app.db import fetch_all, fetch_one

TICKET_STATUSES = ("new", "queued", "processing", "awaiting_approval", "resolved", "needs_human", "failed")
CATEGORIES = ("shipping", "return", "refund", "damaged_item", "address_change", "other")
DECISION_KINDS = ("route", "triage", "proposed", "blocked", "approval", "outcome", "queued", "requeued",
                  "superseded", "kill_switch", "budget", "error")


def inbox(status: str | None = None, category: str | None = None, q: str | None = None,
          limit: int = 200) -> list[dict[str, Any]]:
    where, params = [], {}
    if status:
        where.append("t.status = %(status)s")
        params["status"] = status
    if category:
        where.append("t.category = %(category)s")
        params["category"] = category
    if q:
        where.append("(t.subject ILIKE %(q)s OR t.customer_email ILIKE %(q)s OR t.external_id ILIKE %(q)s "
                     "OR t.order_ref ILIKE %(q)s)")
        params["q"] = f"%{q}%"
    params["limit"] = limit
    return fetch_all(
        f"""SELECT t.*, coalesce(c.cost, 0) AS cost_usd, c.duration_ms,
                   (SELECT count(*) FROM approvals a WHERE a.ticket_id = t.id AND a.status = 'pending') AS pending
            FROM tickets t
            LEFT JOIN LATERAL (
                SELECT sum(cost_usd) AS cost,
                       max(duration_ms) FILTER (WHERE agent = 'supervisor') AS duration_ms
                FROM agent_runs r WHERE r.ticket_id = t.id
            ) c ON true
            {"WHERE " + " AND ".join(where) if where else ""}
            ORDER BY
              CASE t.status WHEN 'processing' THEN 0 WHEN 'queued' THEN 1 WHEN 'awaiting_approval' THEN 2
                            WHEN 'needs_human' THEN 3 WHEN 'failed' THEN 4 ELSE 5 END,
              coalesce(t.finished_at, t.queued_at, t.created_at) DESC, t.id
            LIMIT %(limit)s""",
        params,
    )


def status_counts() -> dict[str, int]:
    rows = fetch_all("SELECT status, count(*) AS n FROM tickets GROUP BY status")
    counts = {s: 0 for s in TICKET_STATUSES}
    counts.update({r["status"]: r["n"] for r in rows})
    return counts


def pending_count() -> int:
    return fetch_one("SELECT count(*) AS n FROM approvals WHERE status = 'pending'")["n"]


def ticket_detail(external_id: str) -> dict[str, Any] | None:
    t = fetch_one("SELECT * FROM tickets WHERE external_id = %s", (external_id,))
    if not t:
        return None
    tid = t["id"]
    runs = fetch_all("SELECT * FROM agent_runs WHERE ticket_id = %s ORDER BY id", (tid,))
    calls = fetch_all("SELECT * FROM tool_calls WHERE ticket_id = %s ORDER BY id", (tid,))
    by_run: dict[int | None, list[dict[str, Any]]] = {}
    for c in calls:
        by_run.setdefault(c["run_id"], []).append(c)
    # group runs: each supervisor run with its subagent runs, newest run first
    sessions = []
    for r in runs:
        if r["parent_run_id"] is None:
            sessions.append({"run": r, "calls": by_run.get(r["id"], []), "children": []})
    for r in runs:
        if r["parent_run_id"] is not None:
            for s in sessions:
                if s["run"]["id"] == r["parent_run_id"]:
                    s["children"].append({"run": r, "calls": by_run.get(r["id"], [])})
    for s in sessions:
        s["cost"] = float(s["run"]["cost_usd"]) + sum(float(c["run"]["cost_usd"]) for c in s["children"])
        s["tokens"] = sum(_tokens(x) for x in [s["run"], *[c["run"] for c in s["children"]]])
    sessions.reverse()
    human_calls = [c for c in calls if c["run_id"] is None]
    order = None
    if t["order_ref"]:
        order = fetch_one("SELECT * FROM orders WHERE id = %s AND lower(customer_email) = lower(%s)",
                          (t["order_ref"].upper(), t["customer_email"]))
    return {
        "ticket": t,
        "sessions": sessions,
        "human_calls": human_calls,
        "approvals": fetch_all("SELECT * FROM approvals WHERE ticket_id = %s ORDER BY id", (tid,)),
        "decisions": fetch_all("SELECT * FROM decisions WHERE ticket_id = %s ORDER BY id", (tid,)),
        "outbox": fetch_all("SELECT * FROM outbox WHERE ticket_id = %s ORDER BY id", (tid,)),
        "order": order,
        "total_cost": sum(float(r["cost_usd"]) for r in runs),
    }


def _tokens(r: dict[str, Any]) -> int:
    return r["input_tokens"] + r["output_tokens"] + r["cache_read_tokens"] + r["cache_creation_tokens"]


def approvals_queue(status: str = "pending") -> list[dict[str, Any]]:
    return fetch_all(
        """SELECT a.*, t.external_id, t.subject, t.body, t.customer_name, t.customer_email, t.category,
                  t.urgency, t.sentiment, t.summary
           FROM approvals a JOIN tickets t ON t.id = a.ticket_id
           WHERE a.status = %s ORDER BY a.created_at""" if status == "pending" else
        """SELECT a.*, t.external_id, t.subject, t.body, t.customer_name, t.customer_email, t.category,
                  t.urgency, t.sentiment, t.summary
           FROM approvals a JOIN tickets t ON t.id = a.ticket_id
           WHERE a.status <> 'pending' ORDER BY a.decided_at DESC NULLS LAST LIMIT 100""",
        (status,) if status == "pending" else None,
    )


def approval(approval_id: int) -> dict[str, Any] | None:
    return fetch_one(
        """SELECT a.*, t.external_id, t.subject, t.body, t.customer_name, t.customer_email, t.category,
                  t.urgency, t.sentiment, t.summary
           FROM approvals a JOIN tickets t ON t.id = a.ticket_id WHERE a.id = %s""",
        (approval_id,),
    )


def decisions(kind: str | None = None, actor: str | None = None, ticket: str | None = None,
              limit: int = 300) -> list[dict[str, Any]]:
    where, params = [], {"limit": limit}
    if kind:
        where.append("d.kind = %(kind)s")
        params["kind"] = kind
    if actor:
        where.append("d.actor ILIKE %(actor)s")
        params["actor"] = f"%{actor}%"
    if ticket:
        where.append("t.external_id ILIKE %(ticket)s")
        params["ticket"] = f"%{ticket}%"
    return fetch_all(
        f"""SELECT d.*, t.external_id FROM decisions d LEFT JOIN tickets t ON t.id = d.ticket_id
            {"WHERE " + " AND ".join(where) if where else ""}
            ORDER BY d.id DESC LIMIT %(limit)s""",
        params,
    )


def decision_actors() -> list[str]:
    return [r["a"] for r in fetch_all(
        "SELECT DISTINCT split_part(actor, ':', 1) AS a FROM decisions ORDER BY 1")]


def metrics() -> dict[str, Any]:
    m: dict[str, Any] = {}
    m["status"] = status_counts()
    m["total_tickets"] = sum(m["status"].values())
    m["handled"] = sum(m["status"][s] for s in ("awaiting_approval", "resolved", "needs_human", "failed"))
    m["resolved"] = m["status"]["resolved"]
    m["approvals_pending"] = pending_count()

    sent = fetch_one(
        """SELECT count(*) AS sent, count(*) FILTER (WHERE NOT edited) AS unedited
           FROM approvals WHERE tool = 'send_reply' AND status = 'executed'"""
    )
    m["replies_sent"] = sent["sent"]
    m["replies_unedited"] = sent["unedited"]
    m["unedited_share"] = (sent["unedited"] / sent["sent"]) if sent["sent"] else None

    per_ticket = fetch_one(
        """WITH t AS (
             SELECT ticket_id, sum(cost_usd) AS cost,
                    sum(input_tokens + output_tokens + cache_read_tokens + cache_creation_tokens) AS tokens,
                    sum(duration_ms) FILTER (WHERE agent = 'supervisor') AS ms
             FROM agent_runs WHERE finished_at IS NOT NULL GROUP BY ticket_id)
           SELECT count(*) AS n, avg(cost) AS avg_cost, sum(cost) AS total_cost, avg(tokens) AS avg_tokens,
                  avg(ms) AS avg_ms, percentile_cont(0.5) WITHIN GROUP (ORDER BY ms) AS p50_ms,
                  percentile_cont(0.95) WITHIN GROUP (ORDER BY ms) AS p95_ms
           FROM t"""
    )
    m["runs"] = per_ticket

    m["per_agent"] = fetch_all(
        """SELECT agent, min(model) AS model, count(*) AS runs, sum(cost_usd) AS total_cost,
                  avg(cost_usd) AS avg_cost,
                  avg(input_tokens + output_tokens + cache_read_tokens + cache_creation_tokens) AS avg_tokens,
                  avg(duration_ms) AS avg_ms
           FROM agent_runs WHERE finished_at IS NOT NULL GROUP BY agent
           ORDER BY CASE agent WHEN 'supervisor' THEN 0 WHEN 'triage' THEN 1 WHEN 'orders' THEN 2
                               WHEN 'policy' THEN 3 WHEN 'responder' THEN 4 ELSE 5 END"""
    )
    m["tool_decisions"] = {r["decision"]: r["n"] for r in fetch_all(
        "SELECT decision, count(*) AS n FROM tool_calls GROUP BY decision")}
    blocked = fetch_one(
        """SELECT count(*) FILTER (WHERE tool IN ('send_reply','issue_refund','cancel_order','update_address')) AS policy,
                  count(*) FILTER (WHERE tool NOT IN ('send_reply','issue_refund','cancel_order','update_address')) AS other,
                  count(DISTINCT ticket_id) FILTER (WHERE tool IN ('send_reply','issue_refund','cancel_order','update_address')) AS tickets
           FROM tool_calls WHERE decision = 'blocked'"""
    )
    m["blocked_policy"], m["blocked_other"], m["blocked_tickets"] = blocked["policy"], blocked["other"], blocked["tickets"]
    m["approvals_by_tool"] = fetch_all(
        """SELECT tool, count(*) AS total,
                  count(*) FILTER (WHERE status = 'pending') AS pending,
                  count(*) FILTER (WHERE status = 'executed') AS executed,
                  count(*) FILTER (WHERE status = 'rejected') AS rejected,
                  count(*) FILTER (WHERE edited) AS edited
           FROM approvals WHERE status <> 'superseded' GROUP BY tool ORDER BY total DESC"""
    )
    m["categories"] = fetch_all(
        "SELECT coalesce(category, 'untriaged') AS category, count(*) AS n FROM tickets "
        "WHERE status NOT IN ('new', 'queued') GROUP BY 1 ORDER BY n DESC"
    )
    return m
