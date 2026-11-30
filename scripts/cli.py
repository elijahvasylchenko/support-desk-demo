"""Support desk CLI.

M1 commands exercise the store and the SDK tools without any LLM:
  tickets [--status S] [--limit N]     list tickets
  ticket T-0001                        show one ticket
  tool T-0001 <tool> '<json args>'     call an SDK tool handler bound to a ticket (risky tools run directly,
                                       because the guard is not in the loop here; use --check to only test policy)
  kill on|off|status                   kill switch
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db import fetch_all  # noqa: E402
from app.tools import store  # noqa: E402
from app.tools.desk_tools import build_desk_tools  # noqa: E402


def cmd_tickets(a: argparse.Namespace) -> None:
    where, params = ("WHERE status = %s", [a.status]) if a.status else ("", [])
    rows = fetch_all(
        f"SELECT external_id, status, category, urgency, customer_email, subject FROM tickets {where} "
        f"ORDER BY id LIMIT %s",
        [*params, a.limit],
    )
    for r in rows:
        print(f"{r['external_id']}  {r['status']:<17} {r['category'] or '-':<15} {r['urgency'] or '-':<7} "
              f"{r['customer_email']:<34} {r['subject']}")


def cmd_ticket(a: argparse.Namespace) -> None:
    t = store.get_ticket_by_external(a.id)
    print(json.dumps(t, indent=2, default=str, ensure_ascii=False))


async def _call_tool(ticket: dict, name: str, args: dict) -> dict:
    for t in build_desk_tools(ticket["id"], ticket["customer_email"]):
        if t.name == name:
            return await t.handler(args)
    raise SystemExit(f"unknown tool {name}")


def cmd_tool(a: argparse.Namespace) -> None:
    ticket = store.get_ticket_by_external(a.id)
    args = json.loads(a.args) if a.args else {}
    if a.check:
        reason = store.check_policy(a.name, args, ticket)
        print("ALLOWED by policy" if reason is None else f"BLOCKED: {reason}")
        return
    result = asyncio.run(_call_tool(ticket, a.name, args))
    flag = ""
    text = result["content"][0]["text"]
    try:
        text = json.dumps(json.loads(text), indent=2, ensure_ascii=False)
    except ValueError:
        pass
    print(flag + text)


def cmd_run(a: argparse.Namespace) -> None:
    from app.agents.runner import run_ticket
    t = store.get_ticket_by_external(a.id)
    print(f"running {a.id}: {t['subject']!r} ...")
    out = asyncio.run(run_ticket(t["id"], dump=Path(a.dump) if a.dump else None, redteam=a.redteam))
    print(f"status={out.status} result={out.result_subtype} cost=${out.cost_usd:.4f} "
          f"tokens={out.tokens} time={out.duration_ms / 1000:.1f}s queued={out.queued} blocked={len(out.blocked)}")
    print(f"summary: {out.summary}")
    if a.trace:
        cmd_trace(a)


def cmd_trace(a: argparse.Namespace) -> None:
    t = store.get_ticket_by_external(a.id)
    print(f"\n== {t['external_id']} [{t['status']}] {t['category']}/{t['urgency']}/{t['sentiment']}  {t['subject']}")
    runs = fetch_all("SELECT * FROM agent_runs WHERE ticket_id = %s ORDER BY id", (t["id"],))
    calls = fetch_all("SELECT * FROM tool_calls WHERE ticket_id = %s ORDER BY id", (t["id"],))
    print("\n-- agent runs")
    for r in runs:
        indent = "  " if r["parent_run_id"] else ""
        print(f"{indent}#{r['id']} {r['agent']:<10} {r['model'] or '':<18} in={r['input_tokens']} "
              f"out={r['output_tokens']} cache_r={r['cache_read_tokens']} cache_w={r['cache_creation_tokens']} "
              f"${float(r['cost_usd']):.4f} {r['duration_ms'] or 0}ms {r['result']}")
    print("\n-- tool calls")
    for c in calls:
        inp = json.dumps(c["input"], ensure_ascii=False)[:110]
        print(f"#{c['id']} {c['agent']:<12} {c['tool']:<15} {c['decision']:<9} {inp}"
              + (f"\n      reason: {c['reason']}" if c["reason"] else ""))
    aps = fetch_all("SELECT * FROM approvals WHERE ticket_id = %s ORDER BY id", (t["id"],))
    if aps:
        print("\n-- approvals")
        for ap in aps:
            print(f"#{ap['id']} {ap['tool']:<15} {ap['status']:<9} {json.dumps(ap['args'], ensure_ascii=False)[:160]}")
    if t["draft_reply"]:
        print(f"\n-- draft reply\n{t['draft_reply']}")
    print(f"\n-- supervisor summary\n{t['summary']}")


def cmd_approvals(a: argparse.Namespace) -> None:
    from app import approvals
    for ap in approvals.list_pending():
        print(f"#{ap['id']:<4} {ap['external_id']} {ap['tool']:<15} {json.dumps(ap['args'], ensure_ascii=False)[:120]}")
        if ap["rationale"]:
            print(f"      why: {ap['rationale']}")


def cmd_decide(a: argparse.Namespace) -> None:
    from app import approvals
    try:
        if a.decision == "approve":
            edits = {"body": a.body} if a.body else None
            print(approvals.approve(a.approval_id, actor="cli", edited_args=edits))
        else:
            print(approvals.reject(a.approval_id, actor="cli", note=a.note))
    except approvals.ApprovalError as exc:
        raise SystemExit(f"error: {exc}")


def cmd_kill(a: argparse.Namespace) -> None:
    if a.state in ("on", "off"):
        store.set_kill_switch(a.state == "on", actor="cli")
    print("kill switch:", "ON" if store.kill_switch_on() else "off")


def main() -> None:
    p = argparse.ArgumentParser(prog="desk")
    sub = p.add_subparsers(required=True)

    s = sub.add_parser("tickets"); s.add_argument("--status"); s.add_argument("--limit", type=int, default=20)
    s.set_defaults(fn=cmd_tickets)
    s = sub.add_parser("ticket"); s.add_argument("id"); s.set_defaults(fn=cmd_ticket)
    s = sub.add_parser("tool"); s.add_argument("id"); s.add_argument("name"); s.add_argument("args", nargs="?")
    s.add_argument("--check", action="store_true", help="only evaluate policy for a risky tool")
    s.set_defaults(fn=cmd_tool)
    s = sub.add_parser("kill"); s.add_argument("state", choices=["on", "off", "status"]); s.set_defaults(fn=cmd_kill)
    s = sub.add_parser("run", help="process one ticket with the agents")
    s.add_argument("id"); s.add_argument("--trace", action="store_true"); s.add_argument("--dump", help="write raw SDK messages (jsonl)")
    s.add_argument("--redteam", action="store_true", help="simulate a compromised supervisor")
    s.set_defaults(fn=cmd_run)
    s = sub.add_parser("trace"); s.add_argument("id"); s.set_defaults(fn=cmd_trace)
    s = sub.add_parser("reset", help="forget agent work on a ticket")
    s.add_argument("id"); s.set_defaults(fn=lambda a: (store.reset_ticket(store.get_ticket_by_external(a.id)["id"]),
                                                       print(f"{a.id} reset")))
    s = sub.add_parser("approvals", help="list pending approvals"); s.set_defaults(fn=cmd_approvals)
    s = sub.add_parser("approve"); s.add_argument("approval_id", type=int); s.add_argument("--body", help="edited reply text")
    s.set_defaults(fn=cmd_decide, decision="approve")
    s = sub.add_parser("reject"); s.add_argument("approval_id", type=int); s.add_argument("--note")
    s.set_defaults(fn=cmd_decide, decision="reject")

    a = p.parse_args()
    try:
        a.fn(a)
    except store.StoreError as exc:
        raise SystemExit(f"error: {exc}")


if __name__ == "__main__":
    main()
