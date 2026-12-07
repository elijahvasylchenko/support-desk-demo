"""Deterministic acceptance checks (no LLM). The live counterparts are in scripts/acceptance/.

test_yaml_rule_for_low_risk_tool_is_applied was an xfail documenting the audit defect
"YAML rules ignored for low-risk tools"; it passes since the fix.
"""

from __future__ import annotations

import asyncio
import textwrap
from decimal import Decimal

import pytest

from tests.test_seed_and_policy import db


def _pre(guard, tool: str, args: dict, agent: str | None = None) -> str:
    h = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": args}
    if agent:
        h["agent_type"] = agent
    return asyncio.run(guard.pre_tool_use(h, "toolu_offline", None))["hookSpecificOutput"]["permissionDecision"]


@pytest.fixture
def guard_for(monkeypatch):
    from app.agents.guard import Guard, RunState
    from app.agents.loader import load_agents
    from app.tools import store

    def make(external_id: str):
        t = store.get_ticket_by_external(external_id)
        store.reset_ticket(t["id"])
        return Guard(RunState(ticket=t, specs=load_agents())), t

    yield make
    store.set_kill_switch(False, actor="test")


@db
def test_yaml_rule_for_low_risk_tool_is_applied(tmp_path, monkeypatch, guard_for):
    from app.agents import guard as guard_mod
    from app.agents.rules import ApprovalRules
    p = tmp_path / "rules.yaml"
    p.write_text(textwrap.dedent("""
        default: approve
        rules:
          - {tool: tag_ticket, action: approve}
    """))
    monkeypatch.setattr(guard_mod, "rules", ApprovalRules(p))
    assert guard_mod.rules.decide("tag_ticket", {}).action == "approve"  # the file is read...
    g, _ = guard_for("T-0016")
    # ...so a triage tag must not run without a human
    assert _pre(g, "mcp__desk__tag_ticket", {"category": "shipping", "urgency": "low", "sentiment": "neutral"},
                agent="triage") == "deny"


@db
def test_queued_tag_is_applied_on_approve_and_low_risk_deny_and_default(tmp_path, monkeypatch, guard_for):
    from app import approvals
    from app.agents import guard as guard_mod
    from app.agents.rules import ApprovalRules
    from app.db import fetch_all, fetch_one
    p = tmp_path / "rules.yaml"
    p.write_text("default: approve\nrules:\n  - {tool: tag_ticket, action: approve}\n"
                 "  - {tool: draft_reply, action: deny}\n")
    monkeypatch.setattr(guard_mod, "rules", ApprovalRules(p))
    g, t = guard_for("T-0016")
    tags = {"category": "damaged_item", "urgency": "normal", "sentiment": "negative"}
    assert _pre(g, "mcp__desk__tag_ticket", tags, agent="triage") == "deny"
    assert fetch_one("SELECT category FROM tickets WHERE id = %s", (t["id"],))["category"] is None
    assert _pre(g, "mcp__desk__draft_reply", {"body": "hi"}, agent="responder") == "deny"   # rule: deny
    assert _pre(g, "mcp__desk__kb_search", {"query": "x"}, agent="policy") == "allow"      # no rule -> auto
    calls = {c["tool"]: (c["decision"], c["reason"]) for c in
             fetch_all("SELECT tool, decision, reason FROM tool_calls WHERE ticket_id = %s", (t["id"],))}
    assert calls["tag_ticket"][0] == "queued" and calls["draft_reply"][0] == "blocked"
    pending = [a for a in approvals.list_pending() if a["ticket_id"] == t["id"]]
    assert [a["tool"] for a in pending] == ["tag_ticket"]
    out = approvals.approve(pending[0]["id"])
    assert out["status"] == "executed"
    row = fetch_one("SELECT category, urgency, sentiment FROM tickets WHERE id = %s", (t["id"],))
    assert row == tags


@pytest.mark.parametrize("yaml_text, msg", [
    ("rules:\n  - {tool: tag_tiket, action: approve}\n", "unknown tool"),
    ("rules:\n  - {tool: kb_search, action: approve}\n", "read-only"),
])
def test_rules_file_rejects_unknown_tool_and_queued_reads(tmp_path, yaml_text, msg):
    from app.agents.rules import ApprovalRules
    p = tmp_path / "rules.yaml"
    p.write_text(yaml_text)
    with pytest.raises(ValueError, match=msg):
        ApprovalRules(p).decide("send_reply", {})


def test_shipped_rules_file_keeps_behaviour():
    from app.agents.rules import ApprovalRules
    r = ApprovalRules()
    assert {t: r.decide(t, {"amount": 10}).action for t in
            ("send_reply", "issue_refund", "cancel_order", "update_address")} == dict.fromkeys(
        ("send_reply", "issue_refund", "cancel_order", "update_address"), "approve")
    assert {t: r.decide(t, {}).action for t in ("kb_search", "get_order", "tag_ticket", "draft_reply")} == dict.fromkeys(
        ("kb_search", "get_order", "tag_ticket", "draft_reply"), "auto")


@db
def test_kill_switch_blocks_hook_and_human_approval(guard_for):
    from app import approvals
    from app.agents.guard import _queue_approval
    from app.tools import store
    g, t = guard_for("T-0018")
    order = store.get_order(t["order_ref"], t["customer_email"])["orders"][0]
    aid, _ = _queue_approval(t["id"], "issue_refund", {"order_id": order["order_id"],
                                                       "amount": order["refundable_remaining"]}, "test")
    assert _pre(g, "mcp__desk__get_order", {}, agent="orders") == "allow"
    store.set_kill_switch(True, actor="test")
    assert _pre(g, "mcp__desk__get_order", {}, agent="orders") == "deny"
    with pytest.raises(approvals.ApprovalError, match="kill switch"):
        approvals.approve(aid)
    assert store.get_order(order["order_id"], t["customer_email"])["orders"][0]["refunded_amount"] == 0
    store.set_kill_switch(False, actor="test")
    assert _pre(g, "mcp__desk__get_order", {}, agent="orders") == "allow"


@db
def test_approve_executes_and_logs_reject_does_not(guard_for):
    from app import approvals
    from app.db import fetch_all, fetch_one
    from app.tools import store
    g, t = guard_for("T-0018")
    order = store.get_order(t["order_ref"], t["customer_email"])["orders"][0]
    amount = order["refundable_remaining"]
    assert _pre(g, "mcp__desk__issue_refund", {"order_id": order["order_id"], "amount": amount, "reason": "r"}) == "deny"
    assert _pre(g, "mcp__desk__send_reply", {"body": "Hello, refund requested."}) == "deny"
    pend = {a["tool"]: a["id"] for a in approvals.list_pending() if a["ticket_id"] == t["id"]}
    assert set(pend) == {"issue_refund", "send_reply"}
    approvals.reject(pend["send_reply"], note="no")
    try:
        approvals.approve(pend["issue_refund"])
        _check_approve_reject(t, order, amount)
    finally:  # the refund really executed: undo it so later tests see the seeded order
        from app.db import conn
        with conn() as c:
            c.execute("UPDATE orders SET refunded_amount = 0 WHERE id = %s", (order["order_id"],))
        store.reset_ticket(t["id"])


def _check_approve_reject(t, order, amount):
    from app.db import fetch_all, fetch_one
    o = fetch_one("SELECT refunded_amount FROM orders WHERE id = %s", (order["order_id"],))
    assert o["refunded_amount"] == Decimal(str(amount))
    assert fetch_one("SELECT count(*) AS n FROM outbox WHERE ticket_id = %s", (t["id"],))["n"] == 0
    kinds = [(d["detail"]["tool"], d["detail"]["decision"]) for d in
             fetch_all("SELECT detail FROM decisions WHERE ticket_id = %s AND kind = 'approval'", (t["id"],))]
    assert kinds == [("send_reply", "rejected"), ("issue_refund", "approved")]
    executed = fetch_all("SELECT tool FROM tool_calls WHERE ticket_id = %s AND decision = 'executed'", (t["id"],))
    assert [r["tool"] for r in executed] == ["issue_refund"]


@db
def test_daily_budget_preflight_runs_no_agent(monkeypatch):
    from app.agents import runner
    from app.config import settings
    from app.db import fetch_one
    from app.tools import store
    t = store.get_ticket_by_external("T-0001")
    store.reset_ticket(t["id"])
    monkeypatch.setattr(runner, "_tokens_today", lambda: 10)
    old = settings.daily_token_budget
    object.__setattr__(settings, "daily_token_budget", 5)
    try:
        out = asyncio.run(runner.run_ticket(t["id"]))
    finally:
        object.__setattr__(settings, "daily_token_budget", old)
    assert out.status == "needs_human"
    assert fetch_one("SELECT count(*) AS n FROM agent_runs WHERE ticket_id = %s", (t["id"],))["n"] == 0


def test_reconcile_keeps_sdk_totals_exact():
    from app.agents.costs import TokenTally, reconcile
    a, b, c = TokenTally(), TokenTally(), TokenTally()
    a.add({"input_tokens": 10, "output_tokens": 1, "cache_read_input_tokens": 500}, "m1")
    b.add({"input_tokens": 30, "output_tokens": 1, "cache_creation_input_tokens": 200}, "m2")
    c.add({"input_tokens": 5, "output_tokens": 1}, "m3")
    model_usage = {
        "claude-haiku-5-5": {"inputTokens": 41, "outputTokens": 300, "cacheReadInputTokens": 500,
                             "cacheCreationInputTokens": 200, "costUSD": 0.0123},
        "claude-sonnet-5-5": {"inputTokens": 5, "outputTokens": 90, "costUSD": 0.02},
    }
    out = reconcile({"supervisor": ("claude-sonnet-5-5", c), "t1": ("claude-haiku-5-5", a),
                     "t2": ("claude-haiku-5-5", b)}, model_usage, 0.0323)
    assert abs(sum(cost for _, cost in out.values()) - 0.0323) < 1e-12
    assert abs(out["t1"][1] + out["t2"][1] - 0.0123) < 1e-12
    assert round(out["t1"][0].output + out["t2"][0].output) == 300   # placeholder output scaled to the SDK's exact


@db
def test_max_turns_counted_across_segments_is_enforced_by_the_hook(guard_for):
    g, _ = guard_for("T-0016")
    spec = g.state.specs
    g.state.turns["triage"] = spec["triage"].max_turns + 1
    h = {"hook_event_name": "PreToolUse", "tool_name": "mcp__desk__tag_ticket", "agent_type": "triage",
         "tool_input": {"category": "shipping", "urgency": "low", "sentiment": "neutral"}}
    out = asyncio.run(g.pre_tool_use(h, "toolu_t", None))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny" and out.get("continue_") is not False
    assert g.state.stop_reason is None                  # a subagent over its limit does not stop the ticket
    g.state.turns["supervisor"] = spec["supervisor"].max_turns       # at the limit: still allowed
    assert _pre(g, "Agent", {"subagent_type": "policy"}) == "allow"
    g.state.turns["supervisor"] += 1
    out = asyncio.run(g.pre_tool_use({"hook_event_name": "PreToolUse", "tool_name": "Agent",
                                      "tool_input": {"subagent_type": "policy"}}, "toolu_s", None))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny" and out["continue_"] is False
    assert g.state.stop_reason == "max_turns" and g.state.limit_hit["agent"] == "supervisor"


@pytest.mark.parametrize("stop, is_error, queued, expected", [
    ("kill_switch", False, [], "queued"),
    ("token_budget", False, [1], "needs_human"),
    ("cost_budget", True, [], "needs_human"),     # was 'failed' before the audit fix
    ("max_turns", False, [], "needs_human"),
    (None, True, [], "failed"),
    (None, True, [1], None),                     # error after approvals were queued: derive from approvals
    (None, False, [], None),
])
def test_final_status(stop, is_error, queued, expected):
    from types import SimpleNamespace
    from app.agents.runner import _final_status
    assert _final_status(stop, SimpleNamespace(is_error=is_error), queued) == expected
    assert _final_status(None, None, []) == "failed"
