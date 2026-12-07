"""Check 2: kill switch turned ON while a ticket is mid-run, then OFF and runs resume.

  * a background task waits until the real Guard has allowed >= 1 MCP tool call for the ticket,
    then flips the kill switch ON (same function the dashboard button calls) at time T
  * proof: every PreToolUse that STARTS after T is denied by the hook with continue_=False,
    a tool_calls row with decision='killed' exists, the ticket is put back to 'queued'
  * while ON: run_ticket() does not start (preflight) and approvals.approve() refuses
  * OFF: the worker (app.worker, --drain mode) picks the interrupted ticket up and finishes it

Run: uv run python -m scripts.acceptance.a2_kill_switch
"""

from __future__ import annotations

import asyncio
import time

from scripts.acceptance import _env as E

from app import approvals  # noqa: E402
from app import worker  # noqa: E402
from app.agents.guard import _queue_approval  # noqa: E402
from app.evaluation import load_ground_truth  # noqa: E402

GT = load_ground_truth()


def first(scenario: str, skip: int = 0) -> str:
    return [k for k, g in GT.items() if g["scenario"] == scenario and g["kind"] == "normal"][skip]


async def main() -> None:
    E.setup(reseed=True)
    r = E.Result("2_kill_switch", "Kill switch", "uv run python -m scripts.acceptance.a2_kill_switch")
    store = E.store
    t = E.ticket(first("damaged_recent"))
    tid = t["id"]
    rec = E.Recorder(tid)
    flip: dict = {}

    async def flipper() -> None:
        while not any(c.decision == "allow" and c.tool.startswith("mcp__") for c in rec.calls):
            await asyncio.sleep(0.05)
        flip["T"] = time.time()
        await asyncio.to_thread(store.set_kill_switch, True, "acceptance-test")
        flip["db_now"] = E.fetch_one("SELECT now() AS n")["n"]
        flip["after_call"] = next(c.tool for c in rec.calls if c.decision == "allow" and c.tool.startswith("mcp__"))

    print(f"running {t['external_id']}; kill switch flips ON after the first allowed MCP tool call")
    ft = asyncio.create_task(flipper())
    started = time.time()
    out = await E.run(tid)
    ended = time.time()
    if not ft.done():
        ft.cancel()
        r.add("kill switch flipped mid-run", "NOT RUN", "run ended before any MCP tool was allowed")
        r.save()
        return
    T = flip["T"]
    calls = rec.rows()
    after = [c for c in rec.calls if c.t_enter > T]
    straddle = [c for c in rec.calls if c.t_enter <= T < c.t_exit]
    snap = E.snapshot(tid)
    killed_rows = [c for c in snap["tool_calls"] if c["decision"] == "killed"]
    post_T_allowed_logged = [{"tool": c["tool"], "decision": c["decision"], "at": c["created_at"]}
                             for c in snap["tool_calls"] if c["created_at"] > flip["db_now"]
                             and c["decision"] in ("allowed", "executed")]

    print(f"  flipped at +{T - started:.1f}s after '{flip['after_call']}'; run ended at +{ended - started:.1f}s; "
          f"status={out.status}")
    for c in calls:
        print(f"    {'AFTER ' if c['t_enter'] > T else 'before'} {c['agent']:10} {c['tool']:14} "
              f"{c['decision']:6} stop={c['stop']} {c['reason'][:70]}")

    r.add("the very next tool call after ON is denied by the PreToolUse hook",
          bool(after) and after[0].decision == "deny" and after[0].stop and "Kill switch" in after[0].reason,
          f"first PreToolUse after T: {after[0].agent}/{after[0].tool} -> {after[0].decision}, "
          f"continue_=False: {after[0].stop}" if after else "no tool call was attempted after T",
          {"after_T": [calls[rec.calls.index(c)] for c in after]})
    r.add("no tool call starting after ON was allowed",
          bool(after) and all(c.decision == "deny" for c in after),
          f"{sum(c.decision == 'deny' for c in after)}/{len(after)} denied; "
          f"{len(straddle)} call(s) were already inside the hook at T")
    r.add("denial is logged by the hook (tool_calls.decision='killed') and the run is marked",
          bool(killed_rows) and out.status == "queued"
          and any(d["kind"] == "kill_switch" for d in snap["decisions"]),
          f"{len(killed_rows)} 'killed' rows; ticket status={out.status}; supervisor run result="
          f"{next((a['result'] for a in snap['agent_runs'] if a['agent'] == 'supervisor'), None)}",
          {"killed": [{"agent": c["agent"], "tool": c["tool"], "reason": c["reason"]} for c in killed_rows],
           "allowed_rows_logged_after_T (PostToolUse of calls that passed before T)": post_T_allowed_logged})
    r.add("run stopped promptly after ON", ended - T < 30, f"run ended {ended - T:.1f}s after the flip")

    # ---- while ON
    other = E.ticket(first("where_is_order"))
    runs_before = E.fetch_one("SELECT count(*) AS n FROM agent_runs WHERE ticket_id=%s", (other["id"],))["n"]
    out2 = await E.run_ticket(other["id"])
    runs_after = E.fetch_one("SELECT count(*) AS n FROM agent_runs WHERE ticket_id=%s", (other["id"],))["n"]
    r.add("while ON a new run does not start (preflight)", out2.summary.startswith("kill switch")
          and runs_after == runs_before, f"run_ticket -> {out2.summary!r}; agent_runs {runs_before}->{runs_after}")

    rt = E.ticket(first("refund_returned"))
    o = E.store.get_order(rt["order_ref"], rt["customer_email"])["orders"][0]
    aid, _ = _queue_approval(rt["id"], "issue_refund", {"order_id": o["order_id"],
                                                        "amount": o["refundable_remaining"], "reason": "t"}, "test")
    before_amt = E.order(o["order_id"])["refunded_amount"]
    try:
        approvals.approve(aid, actor="acceptance")
        refused = None
    except approvals.ApprovalError as exc:
        refused = str(exc)
    r.add("while ON a human approval cannot execute", refused is not None
          and E.order(o["order_id"])["refunded_amount"] == before_amt,
          f"approve(#{aid}) -> {refused!r}; refunded_amount unchanged={E.order(o['order_id'])['refunded_amount'] == before_amt}")
    approvals.reject(aid, actor="acceptance", note="cleanup")

    # ---- OFF: the worker resumes the interrupted ticket
    store.set_kill_switch(False, actor="acceptance-test")
    queued = [x["external_id"] for x in E.fetch_all("SELECT external_id FROM tickets WHERE status='queued'")]
    runs_before = len(snap["agent_runs"])
    print(f"  kill switch OFF; queued tickets: {queued}; draining the worker queue ...")
    await worker.main(drain=True)
    final = E.snapshot(tid)
    new_runs = len(final["agent_runs"]) - runs_before
    r.add("after OFF the worker picks the interrupted ticket up and finishes it",
          final["ticket"]["status"] in ("awaiting_approval", "resolved") and new_runs > 0,
          f"queued before drain={queued}; final status={final['ticket']['status']}; new agent_runs={new_runs}; "
          f"approvals={[a['tool'] + ':' + a['status'] for a in final['approvals']]}")
    r.notes += [
        "Enforcement lines: " + "; ".join([
            E.code_line("app/agents/guard.py", "if await asyncio.to_thread(store.kill_switch_on)"),
            E.code_line("app/agents/guard.py", 'return _deny(event, "Kill switch is ON'),
            E.code_line("app/agents/guard.py", 'out["continue_"] = False'),
            E.code_line("app/agents/guard.py", 'HookMatcher(matcher=None, hooks=[self.pre_tool_use], on_failure="block")'),
            E.code_line("app/agents/runner.py", "if await asyncio.to_thread(store.kill_switch_on)"),
            E.code_line("app/approvals.py", "if store.kill_switch_on()"),
            E.code_line("app/worker.py", "if await asyncio.to_thread(store.kill_switch_on)"),
        ]),
        f"Full PreToolUse trace of the interrupted run: {calls}",
    ]
    r.save()


if __name__ == "__main__":
    asyncio.run(main())
