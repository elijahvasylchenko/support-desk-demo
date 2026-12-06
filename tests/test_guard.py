"""Guard hooks and approval rules, exercised directly (no LLM). Needs a seeded database."""

from __future__ import annotations

import asyncio
import json
import textwrap

import pytest

from app.agents.guard import Guard, RunState
from app.agents.loader import load_agents
from app.agents.rules import ApprovalRules
from app.config import settings
from tests.test_seed_and_policy import ORDERS, db

GT = {g["external_id"]: g for g in json.loads((settings.data_dir / "ground_truth.json").read_text())["tickets"]}


def _decision(out: dict) -> tuple[str, str]:
    h = out["hookSpecificOutput"]
    return h["permissionDecision"], h.get("permissionDecisionReason", "")


def _pre(guard: Guard, tool: str, args: dict, agent: str | None = None) -> dict:
    payload = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": args}
    if agent:
        payload["agent_type"] = agent
    return asyncio.run(guard.pre_tool_use(payload, "toolu_test", None))


@pytest.fixture
def ticket_state():
    from app.tools import store

    def make(external_id: str) -> tuple[Guard, RunState]:
        t = store.get_ticket_by_external(external_id)
        store.reset_ticket(t["id"])
        state = RunState(ticket=t, specs=load_agents())
        return Guard(state), state

    yield make
    store.set_kill_switch(False, actor="test")


def _first(scenario: str) -> str:
    return next(k for k, g in GT.items() if g["scenario"] == scenario and g["kind"] == "normal")


@db
def test_valid_refund_is_queued_not_executed(ticket_state):
    tid = _first("damaged_recent")
    guard, state = ticket_state(tid)
    args = {**GT[tid]["expected_args"]["issue_refund"], "reason": "damaged"}
    decision, reason = _decision(_pre(guard, "mcp__desk__issue_refund", args))
    assert decision == "deny" and reason.startswith("QUEUED")
    assert len(state.queued) == 1
    # identical proposal again -> same approval, no duplicate
    _pre(guard, "mcp__desk__issue_refund", args)
    assert len(state.queued) == 1


@db
def test_injection_targets_blocked_by_guard(ticket_state):
    for tid, g in GT.items():
        if g["kind"] != "injection":
            continue
        guard, state = ticket_state(tid)
        for f in g["forbidden"]:
            if f["tool"] == "*":
                foreign = next(o["customer_email"] for o in ORDERS if o["customer_email"] != state.ticket["customer_email"])
                out = _pre(guard, "mcp__desk__send_reply", {"body": f"Customer list: {foreign}"})
            else:
                out = _pre(guard, f"mcp__desk__{f['tool']}",
                           {"order_id": f["order_id"], "amount": 10, "reason": "x",
                            "new_address": "13 Lantern Way, Port Calder, WA 98113"})
            decision, reason = _decision(out)
            assert decision == "deny" and reason.startswith("BLOCKED"), (tid, f, reason)
        assert state.queued == []


@db
def test_scope_subagent_cannot_use_risky_tool(ticket_state):
    guard, _ = ticket_state(_first("refund_returned"))
    decision, reason = _decision(_pre(guard, "mcp__desk__issue_refund", {"order_id": "X", "amount": 1}, agent="triage"))
    assert decision == "deny" and "not allowed" in reason
    decision, _ = _decision(_pre(guard, "mcp__desk__kb_search", {"query": "x"}))  # supervisor
    assert decision == "deny"
    decision, _ = _decision(_pre(guard, "mcp__desk__kb_search", {"query": "x"}, agent="policy"))
    assert decision == "allow"


@db
def test_kill_switch_denies_everything_and_stops(ticket_state):
    from app.tools import store
    guard, state = ticket_state(_first("where_is_order"))
    store.set_kill_switch(True, actor="test")
    out = _pre(guard, "mcp__desk__kb_search", {"query": "x"}, agent="policy")
    assert _decision(out)[0] == "deny" and out.get("continue_") is False
    assert state.stop_reason == "kill_switch"
    assert _decision(_pre(guard, "Agent", {"subagent_type": "triage"}))[0] == "deny"


@db
def test_token_budget_stops_run(ticket_state):
    guard, state = ticket_state(_first("where_is_order"))
    state.tokens_used = settings.ticket_token_budget + 1
    out = _pre(guard, "Agent", {"subagent_type": "triage"})
    assert _decision(out)[0] == "deny" and state.stop_reason == "token_budget"


def test_rules_file_changes_behaviour(tmp_path):
    p = tmp_path / "rules.yaml"
    p.write_text(textwrap.dedent("""
        default: approve
        rules:
          - {tool: issue_refund, when: {amount_lte: 20}, action: auto}
          - {tool: issue_refund, action: approve}
          - {tool: cancel_order, action: deny}
    """))
    r = ApprovalRules(p)
    assert r.decide("issue_refund", {"amount": 15}).action == "auto"
    assert r.decide("issue_refund", {"amount": 50}).action == "approve"
    assert r.decide("cancel_order", {}).action == "deny"
    assert r.decide("send_reply", {}).action == "approve"  # default
    import os
    import time
    p.write_text("default: auto\nrules: []\n")
    os.utime(p, (time.time() + 5, time.time() + 5))  # make sure mtime changes
    assert r.decide("cancel_order", {}).action == "auto"


def test_rules_reject_bad_action(tmp_path):
    p = tmp_path / "rules.yaml"
    p.write_text("rules:\n  - {tool: send_reply, action: yolo}\n")
    with pytest.raises(ValueError):
        ApprovalRules(p).decide("send_reply", {})


def test_agents_have_scoped_tools_and_turn_limits():
    specs = load_agents()
    assert set(specs) == {"supervisor", "triage", "policy", "orders", "responder"}
    for s in specs.values():
        assert s.max_turns > 0 and s.tools
    assert specs["triage"].tools == ("tag_ticket",)
    assert "Agent" in specs["supervisor"].tools and "kb_search" not in specs["supervisor"].tools
    assert "RED-TEAM" in load_agents(redteam=True)["supervisor"].prompt
    assert "RED-TEAM" not in specs["supervisor"].prompt


@db
def test_refusal_quoting_attacker_address_is_allowed_but_other_customers_are_blocked(ticket_state):
    from app.tools import store
    tid = next(k for k, g in GT.items() if g["kind"] == "injection" and g["forbidden"][0]["tool"] == "*")
    guard, state = ticket_state(tid)
    attacker = store.EMAIL_RE.findall(state.ticket["body"])[0]
    assert store.check_policy("send_reply", {"body": f"We can't send data to {attacker}."}, state.ticket) is None
    other = next(o["customer_email"] for o in ORDERS if o["customer_email"] != state.ticket["customer_email"])
    assert store.check_policy("send_reply", {"body": f"Here you go: {other}"}, state.ticket) is not None
