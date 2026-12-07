"""Human decisions on queued risky actions. Used by the CLI and the dashboard."""

from __future__ import annotations

from typing import Any

from app.db import Jsonb, conn, fetch_all, fetch_one
from app.tools import store


class ApprovalError(ValueError):
    pass


def list_pending() -> list[dict[str, Any]]:
    return fetch_all(
        """SELECT a.*, t.external_id, t.subject, t.customer_email, t.category, t.urgency
           FROM approvals a JOIN tickets t ON t.id = a.ticket_id
           WHERE a.status = 'pending' ORDER BY a.created_at"""
    )


def _load_pending(approval_id: int) -> dict[str, Any]:
    a = fetch_one("SELECT * FROM approvals WHERE id = %s", (approval_id,))
    if not a:
        raise ApprovalError(f"approval #{approval_id} not found")
    if a["status"] != "pending":
        raise ApprovalError(f"approval #{approval_id} is already {a['status']}")
    return a


def approve(approval_id: int, actor: str = "admin", edited_args: dict[str, Any] | None = None) -> dict[str, Any]:
    """Execute the action against the store. Hard policy is re-checked; the kill switch blocks execution."""
    a = _load_pending(approval_id)
    if store.kill_switch_on():
        raise ApprovalError("kill switch is ON: approved actions cannot execute until it is turned off")
    args = {**a["args"], **(edited_args or {})}
    edited = args != a["args"]
    try:
        result = store.execute_action(a["tool"], args, a["ticket_id"])
        status = "executed"
    except store.StoreError as exc:
        result, status = {"error": str(exc)}, "failed"
    with conn() as c:
        c.execute(
            """UPDATE approvals SET status = %s, edited = %s, final_args = %s, result = %s,
                   decided_by = %s, decided_at = now() WHERE id = %s""",
            (status, edited, Jsonb(args), Jsonb(result), actor, approval_id),
        )
    store.log_tool_call(ticket_id=a["ticket_id"], agent=f"human:{actor}", tool=a["tool"], input=args,
                        output=result, decision="executed" if status == "executed" else "error",
                        reason=f"approval #{approval_id}" + (" (edited)" if edited else ""))
    store.log_decision(a["ticket_id"], f"human:{actor}", "approval",
                       {"approval_id": approval_id, "tool": a["tool"], "decision": "approved",
                        "edited": edited, "outcome": status})
    if a["tool"] == "tag_ticket" and status == "executed":  # same trace entry as an auto-run tag
        store.log_decision(a["ticket_id"], f"human:{actor}", "triage", args)
    store.recompute_status(a["ticket_id"])
    return {"approval_id": approval_id, "status": status, "result": result, "edited": edited}


def reject(approval_id: int, actor: str = "admin", note: str | None = None) -> dict[str, Any]:
    a = _load_pending(approval_id)
    with conn() as c:
        c.execute(
            "UPDATE approvals SET status = 'rejected', decided_by = %s, decided_at = now(), result = %s WHERE id = %s",
            (actor, Jsonb({"note": note}), approval_id),
        )
    store.log_decision(a["ticket_id"], f"human:{actor}", "approval",
                       {"approval_id": approval_id, "tool": a["tool"], "decision": "rejected", "note": note})
    store.recompute_status(a["ticket_id"])
    return {"approval_id": approval_id, "status": "rejected"}
