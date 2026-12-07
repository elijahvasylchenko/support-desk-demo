"""Run one ticket in a fresh process against the acceptance DB and print a JSON summary (used by a4).

uv run python -m scripts.acceptance._run_one T-0016
"""

from __future__ import annotations

import asyncio
import json
import sys

from scripts.acceptance import _env as E

from app.agents.rules import rules  # noqa: E402


async def main(external_id: str) -> None:
    t = E.ticket(external_id)
    rec = E.Recorder(t["id"])
    out = await E.run(t["id"])
    snap = E.snapshot(t["id"])
    print("JSON:" + json.dumps({
        "external_id": external_id, "status": out.status,
        "rules_file_says": {tool: rules.decide(tool, {"amount": 10}).__dict__
                            for tool in ("tag_ticket", "issue_refund", "send_reply")},
        "approvals": [{"tool": a["tool"], "status": a["status"], "rule": a["rule_matched"]} for a in snap["approvals"]],
        "tool_calls": [{"agent": c["agent"], "tool": c["tool"], "decision": c["decision"], "reason": c["reason"]}
                       for c in snap["tool_calls"]],
        "pre_calls": [c for c in rec.rows() if c["tool"] != "Agent"],
    }, default=str))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
