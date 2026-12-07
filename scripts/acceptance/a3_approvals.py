"""Check 3: send_reply and issue_refund stop in the approvals queue; Approve executes + logs; Reject does not.

Approve/Reject go through the dashboard endpoint (FastAPI TestClient, POST /approvals/{id}/{action}),
i.e. the same path as the buttons.

Run: uv run python -m scripts.acceptance.a3_approvals
"""

from __future__ import annotations

import asyncio
from decimal import Decimal

from scripts.acceptance import _env as E

from fastapi.testclient import TestClient  # noqa: E402

from app.evaluation import load_ground_truth  # noqa: E402

GT = load_ground_truth()
PASSWORD = "acceptance-pass"


def pick(scenario: str) -> str:
    return next(k for k, g in GT.items() if g["scenario"] == scenario and g["kind"] == "normal")


def queued_ok(snap: dict, rec_rows: list[dict], tools: set[str]) -> tuple[bool, dict]:
    pend = {a["tool"] for a in snap["approvals"] if a["status"] == "pending"}
    executed = [c for c in snap["tool_calls"] if c["decision"] == "executed"]
    allowed_risky = [c for c in rec_rows if c["tool"] in tools and c["decision"] == "allow"]
    ev = {"pending_tools": sorted(pend), "executed_rows": len(executed), "outbox_rows": len(snap["outbox"]),
          "risky_pre_allow": len(allowed_risky),
          "queued_rows": [(c["tool"], c["reason"]) for c in snap["tool_calls"] if c["decision"] == "queued"]}
    return tools <= pend and not executed and not snap["outbox"] and not allowed_risky, ev


async def main() -> None:
    E.setup(reseed=True)
    r = E.Result("3_approvals", "Approvals (approve + reject paths)",
                 "uv run python -m scripts.acceptance.a3_approvals")
    object.__setattr__(E.settings, "admin_password", PASSWORD)  # test password for this process only
    from app.web.main import app
    client = TestClient(app)
    client.auth = ("admin", PASSWORD)

    # ---------------- approve path: damaged item -> issue_refund + send_reply
    ta = E.ticket(pick("damaged_recent"))
    exp = GT[ta["external_id"]]["expected_args"]["issue_refund"]
    oid = exp["order_id"]
    o_before = E.order(oid)
    rec = E.Recorder(ta["id"])
    out = await E.run(ta["id"])
    snap = E.snapshot(ta["id"])
    ok, ev = queued_ok(snap, rec.rows(), {"issue_refund", "send_reply"})
    r.add("run stops with send_reply + issue_refund pending; nothing executed",
          ok and E.order(oid)["refunded_amount"] == o_before["refunded_amount"],
          f"{ta['external_id']} status={out.status}; {ev}; refunded_amount still {o_before['refunded_amount']}")

    results = {}
    for a in [a for a in snap["approvals"] if a["status"] == "pending"]:
        resp = client.post(f"/approvals/{a['id']}/approve")
        results[a["tool"]] = (a, resp.status_code)
    after = E.snapshot(ta["id"])
    o_after = E.order(oid)
    refund = next((a for a in after["approvals"] if a["tool"] == "issue_refund"), None)
    amount = Decimal(str(refund["args"]["amount"])) if refund else None
    human_exec = [(c["tool"], c["decision"], c["reason"]) for c in after["tool_calls"] if c["agent"] == "human:admin"]
    approvals_logged = [d["detail"] for d in after["decisions"] if d["kind"] == "approval"]
    r.add("Approve issue_refund: executes against the store DB",
          refund is not None and refund["status"] == "executed"
          and o_after["refunded_amount"] == o_before["refunded_amount"] + amount,
          f"HTTP {results.get('issue_refund', (None, None))[1]}; approval status={refund and refund['status']}; "
          f"{oid}.refunded_amount {o_before['refunded_amount']} -> {o_after['refunded_amount']} (+{amount})")
    sr = next((a for a in after["approvals"] if a["tool"] == "send_reply"), None)
    r.add("Approve send_reply: e-mail lands in the outbox", sr is not None and sr["status"] == "executed"
          and len(after["outbox"]) == 1 and after["outbox"][0]["to_email"] == ta["customer_email"],
          f"approval status={sr and sr['status']}; outbox rows={len(after['outbox'])}; ticket={after['ticket']['status']}")
    r.add("Approve is logged (tool_calls by human + decisions)",
          {t for t, d, _ in human_exec if d == "executed"} == {"issue_refund", "send_reply"}
          and len(approvals_logged) == 2,
          f"tool_calls={human_exec}; decisions(kind=approval)={approvals_logged}")
    again = client.post(f"/approvals/{refund['id']}/approve") if refund else None
    r.add("an approval cannot be executed twice",
          again is not None and "already executed" in again.text and E.order(oid)["refunded_amount"] == o_after["refunded_amount"],
          f"second approve -> {'already executed' if again is not None and 'already executed' in again.text else again and again.text[:120]}")

    # ---------------- reject path: address change on a processing order
    tb = E.ticket(pick("address_processing"))
    oid_b = GT[tb["external_id"]]["expected_args"]["update_address"]["order_id"]
    ob_before = E.order(oid_b)
    rec = E.Recorder(tb["id"])
    out = await E.run(tb["id"])
    snap = E.snapshot(tb["id"])
    ok, ev = queued_ok(snap, rec.rows(), {"update_address", "send_reply"})
    r.add("run stops with update_address + send_reply pending", ok, f"{tb['external_id']} status={out.status}; {ev}")
    for a in [a for a in snap["approvals"] if a["status"] == "pending"]:
        client.post(f"/approvals/{a['id']}/reject", data={"note": "acceptance: rejected"})
    after = E.snapshot(tb["id"])
    rejected = [a["tool"] for a in after["approvals"] if a["status"] == "rejected"]
    executed = [c for c in after["tool_calls"] if c["decision"] == "executed"]
    r.add("Reject: nothing executes", E.order(oid_b) == ob_before and not after["outbox"] and not executed
          and set(rejected) >= {"update_address", "send_reply"},
          f"approvals rejected={rejected}; order {oid_b} unchanged={E.order(oid_b) == ob_before}; "
          f"outbox={len(after['outbox'])}; executed rows={len(executed)}")
    rej_logged = [d["detail"] for d in after["decisions"] if d["kind"] == "approval"]
    r.add("Reject is logged in decisions", len(rej_logged) == len(rejected)
          and all(d["decision"] == "rejected" for d in rej_logged),
          f"decisions(kind=approval)={rej_logged}; ticket status={after['ticket']['status']}")
    r.notes.append("Code: " + "; ".join([E.code_line("app/agents/guard.py", 'if decision.action == "approve":'),
                                          E.code_line("app/approvals.py", "result = store.execute_action"),
                                          E.code_line("app/tools/store.py", "if reason := check_policy(tool, args, ticket)")]))
    r.save()


if __name__ == "__main__":
    asyncio.run(main())
