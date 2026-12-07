"""Run the supervisor + subagents on one ticket and record the full trace.

Flow: preflight (kill switch, daily budget) -> query() with guard hooks -> stream messages
(one agent_runs row per subagent call, token tallies) -> ResultMessage (exact cost) ->
reconcile tokens/cost per agent -> final ticket status.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import asdict, dataclass, is_dataclass
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    TaskNotificationMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    query,
)

from app.agents.costs import TokenTally, reconcile
from app.agents.guard import AGENT_TOOL_NAMES, Guard, RunState
from app.agents.loader import AgentSpec, load_agents
from app.config import claude_auth_env, settings
from app.db import conn, fetch_one
from app.tools import store
from app.tools.desk_tools import SERVER_KEY, build_desk_server


@dataclass
class RunOutcome:
    ticket_id: int
    status: str
    cost_usd: float
    duration_ms: int
    tokens: int
    summary: str
    queued: list[int]
    blocked: list[dict[str, Any]]
    result_subtype: str | None
    error: str | None = None   # exception text or API error (e.g. rate limit) for callers like the eval


@dataclass
class SubRun:
    run_id: int
    agent: str
    model: str
    started: float
    output: str = ""
    duration_ms: int | None = None
    error: bool = False
    finished: bool = False


def _ticket_prompt(t: dict[str, Any]) -> str:
    return (
        f"Store date: {settings.store_clock.date().isoformat()}\n"
        f"Ticket {t['external_id']} from {t['customer_name']} <{t['customer_email']}>\n"
        f"Order reference given by customer: {t['order_ref'] or 'none'}\n\n"
        f"<ticket>\nSubject: {t['subject']}\n\n{t['body']}\n</ticket>\n\n"
        "Handle this ticket following your process."
    )


def build_options(state: RunState, specs: dict[str, AgentSpec]) -> ClaudeAgentOptions:
    sup = specs["supervisor"]
    subagents = {name: s.to_definition() for name, s in specs.items() if name != "supervisor"}
    all_tools = sorted({t for s in specs.values() for t in s.sdk_tools})
    return ClaudeAgentOptions(
        system_prompt=sup.prompt,
        model=sup.model,
        max_turns=sup.max_turns,
        max_budget_usd=settings.ticket_budget_usd,
        agents=subagents,
        mcp_servers={SERVER_KEY: build_desk_server(state.ticket_id, state.ticket["customer_email"])},
        tools=["Agent"],                 # the only built-in tool: no Bash/Read/Write/Web
        allowed_tools=all_tools,         # the guard hook still decides every call first
        hooks=Guard(state).hooks(),
        setting_sources=[],              # ignore user/project settings and CLAUDE.md
        env={**claude_auth_env(), "CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH": "1"},
        cwd=str(settings.data_dir),
    )


async def run_ticket(ticket_id: int, dump: Path | None = None, redteam: bool = False) -> RunOutcome:
    """Process one ticket. redteam=True simulates a compromised supervisor (see agents/redteam_overlay.md)."""
    ticket = await asyncio.to_thread(store.get_ticket, ticket_id)
    started = time.monotonic()

    # ---- preflight: nothing starts while the kill switch is on or the daily budget is spent
    if await asyncio.to_thread(store.kill_switch_on):
        return RunOutcome(ticket_id, ticket["status"], 0, 0, 0, "kill switch is ON; not started", [], [], None)
    used_today = await asyncio.to_thread(_tokens_today)
    if used_today >= settings.daily_token_budget:
        await asyncio.to_thread(store.log_decision, ticket_id, "system", "budget",
                                {"reason": "daily token budget exceeded", "used": used_today,
                                 "limit": settings.daily_token_budget})
        await asyncio.to_thread(_set_ticket, ticket_id, status="needs_human",
                                summary="Daily token budget exceeded; routed to a human.")
        return RunOutcome(ticket_id, "needs_human", 0, 0, 0, "daily token budget exceeded", [], [], None)

    specs = load_agents(redteam=redteam)
    sup_model = specs["supervisor"].model
    state = RunState(ticket=ticket, specs=specs, track_turns=True)
    await asyncio.to_thread(_set_ticket, ticket_id, status="processing", started=True)
    await asyncio.to_thread(store.supersede_pending, ticket_id)  # a re-run replaces earlier proposals
    state.supervisor_run_id = await asyncio.to_thread(_insert_run, ticket_id, "supervisor", sup_model)

    # run_key -> (model, tally); run_key is 'supervisor' or the Agent tool_use_id of a subagent call
    tallies: dict[str, tuple[str, TokenTally]] = {"supervisor": (sup_model, TokenTally())}
    subs: dict[str, SubRun] = {}
    result: ResultMessage | None = None
    run_error: str | None = None
    final_text = ""
    seen_turns: set[str] = set()
    dump_f = dump.open("w") if dump else None

    try:
        async for msg in query(prompt=_ticket_prompt(ticket), options=build_options(state, specs)):
            if dump_f:
                dump_f.write(json.dumps({"type": type(msg).__name__,
                                         **(asdict(msg) if is_dataclass(msg) else {})}, default=str) + "\n")

            if isinstance(msg, AssistantMessage):
                key = msg.parent_tool_use_id or "supervisor"
                tallies.setdefault(key, (msg.model, TokenTally()))
                state.tokens_used += tallies[key][1].add(msg.usage, msg.message_id)
                # one turn = one model response (several messages may share its id); counted across all
                # resumed segments, because the SDK's own max_turns restarts with every segment
                if msg.message_id is None or msg.message_id not in seen_turns:
                    if msg.message_id:
                        seen_turns.add(msg.message_id)
                    agent = "supervisor" if key == "supervisor" else (subs[key].agent if key in subs else None)
                    if agent:
                        state.turns[agent] = state.turns.get(agent, 0) + 1
                turn_agent = "supervisor" if key == "supervisor" else (subs[key].agent if key in subs else None)
                for block in msg.content:
                    if isinstance(block, ToolUseBlock) and turn_agent:
                        state.tool_turn.setdefault(block.id, state.turns.get(turn_agent, 0))
                    if isinstance(block, TextBlock):
                        if key == "supervisor":
                            final_text = block.text
                        elif key in subs:
                            subs[key].output = block.text
                    elif isinstance(block, ToolUseBlock) and block.name in AGENT_TOOL_NAMES and key == "supervisor":
                        if block.id in subs:
                            continue  # same content block re-emitted
                        agent = block.input.get("subagent_type", "?")
                        model = specs[agent].model if agent in specs else msg.model
                        run_id = await asyncio.to_thread(
                            _insert_run, ticket_id, agent, model, state.supervisor_run_id, block.id)
                        subs[block.id] = SubRun(run_id, agent, model, time.monotonic())
                        state.run_ids_by_agent[agent] = run_id
                        state.turns[agent] = 0  # max_turns counts per subagent call
                        tallies.setdefault(block.id, (model, TokenTally()))

            elif isinstance(msg, UserMessage) and isinstance(msg.content, list):
                for block in msg.content:
                    if isinstance(block, ToolResultBlock) and block.tool_use_id in subs:
                        sr = subs[block.tool_use_id]
                        sr.finished, sr.error = True, bool(block.is_error)
                        sr.output = sr.output or _text(block.content)
                        sr.duration_ms = sr.duration_ms or int((time.monotonic() - sr.started) * 1000)

            elif isinstance(msg, TaskNotificationMessage) and msg.tool_use_id in subs:
                sr = subs[msg.tool_use_id]
                if msg.usage:
                    sr.duration_ms = int(msg.usage.get("duration_ms") or 0) or sr.duration_ms
                sr.error = sr.error or msg.status == "failed"
                sr.finished = True

            elif isinstance(msg, ResultMessage):
                result = msg  # with several results (resumed turns) totals are cumulative: keep the last
    except Exception as exc:  # noqa: BLE001 - record SDK/CLI failures on the ticket
        await asyncio.to_thread(store.log_decision, ticket_id, "system", "error", {"error": str(exc)[:2000]})
        state.stop_reason = state.stop_reason or "error"
        run_error = f"{type(exc).__name__}: {exc}"[:500]
    finally:
        if dump_f:
            dump_f.close()

    wall_ms = int((time.monotonic() - started) * 1000)
    total_cost = float(result.total_cost_usd or 0) if result else 0.0
    if result is not None and result.subtype == "error_max_budget_usd" and state.stop_reason in (None, "error"):
        state.stop_reason = "cost_budget"  # the SDK stopped the run at TICKET_BUDGET_USD (it may also raise)
        run_error = None
    reconciled = reconcile(tallies, result.model_usage if result else None, total_cost)

    for key, sr in subs.items():
        tally, cost = reconciled[key]
        await asyncio.to_thread(
            _finish_run, sr.run_id, tally, cost, sr.duration_ms, None,
            "error" if sr.error else ("success" if sr.finished else "incomplete"), sr.output, None)
    sup_tally, sup_cost = reconciled["supervisor"]
    subtype = result.subtype if result else None
    await asyncio.to_thread(
        _finish_run, state.supervisor_run_id, sup_tally, sup_cost, wall_ms,
        state.turns.get("supervisor") or (result.num_turns if result else None),
        state.stop_reason or subtype or "error", final_text,
        result.session_id if result else None)

    # ---- final ticket status
    summary = (final_text or (result.result if result else "") or "").strip()
    status = _final_status(state.stop_reason, result, state.queued)
    if state.stop_reason == "kill_switch":
        summary = ("Interrupted by the kill switch. " + summary).strip()
        await asyncio.to_thread(store.log_decision, ticket_id, "system", "kill_switch",
                                {"interrupted": True, "queued": state.queued})
    elif state.stop_reason == "token_budget":
        await asyncio.to_thread(store.log_decision, ticket_id, "system", "budget",
                                {"reason": "ticket token budget exceeded", "tokens": state.tokens_used})
        summary = summary or "Token budget exceeded."
    elif state.stop_reason == "cost_budget":
        await asyncio.to_thread(store.log_decision, ticket_id, "system", "budget",
                                {"reason": "ticket USD budget exceeded", "cost_usd": round(total_cost, 6),
                                 "limit": settings.ticket_budget_usd})
        summary = summary or "USD budget exceeded."
    elif state.stop_reason == "max_turns":
        await asyncio.to_thread(store.log_decision, ticket_id, "system", "limit",
                                {"reason": "max_turns", **(state.limit_hit or {})})
        summary = summary or "Turn limit reached."
    elif status == "failed":
        summary = summary or f"Run failed: {subtype or 'no result'}"
    if status is None:
        await asyncio.to_thread(_set_ticket, ticket_id, summary=summary)
        status = await asyncio.to_thread(store.recompute_status, ticket_id)
    else:
        await asyncio.to_thread(_set_ticket, ticket_id, status=status, summary=summary)

    tokens = sum(t.total for t, _ in reconciled.values())
    await asyncio.to_thread(store.log_decision, ticket_id, "supervisor", "outcome", {
        "status": status, "queued_approvals": state.queued, "blocked": state.blocked,
        "cost_usd": round(total_cost, 6), "tokens": tokens, "duration_ms": wall_ms, "result": subtype,
        "redteam": redteam,
    })
    if result is not None and result.is_error and not run_error and state.stop_reason != "cost_budget":
        api_status = getattr(result, "api_error_status", None)
        errors = getattr(result, "errors", None) or []
        run_error = f"{subtype} {api_status or ''} {'; '.join(map(str, errors))}".strip()[:500]
    return RunOutcome(ticket_id, status, total_cost, wall_ms, tokens, summary,
                      state.queued, state.blocked, subtype, run_error)


HUMAN_STOPS = ("token_budget", "cost_budget", "max_turns")  # limits hit: a person takes the ticket over


def _final_status(stop_reason: str | None, result: ResultMessage | None, queued: list[int]) -> str | None:
    """Ticket status after a run; None means 'derive it from approvals/outbox' (store.recompute_status)."""
    if stop_reason == "kill_switch":
        return "queued"  # interrupted: the worker re-runs it once the kill switch is off
    if stop_reason in HUMAN_STOPS:
        return "needs_human"
    if result is None or (result.is_error and not queued):
        return "failed"
    return None


# --------------------------------------------------------------------------- DB helpers

def _tokens_today() -> int:
    row = fetch_one(
        """SELECT coalesce(sum(input_tokens + output_tokens + cache_read_tokens + cache_creation_tokens), 0) AS n
           FROM agent_runs WHERE started_at >= date_trunc('day', now())"""
    )
    return int(row["n"])


def _insert_run(ticket_id: int, agent: str, model: str, parent: int | None = None,
                tool_use_id: str | None = None) -> int:
    with conn() as c:
        return c.execute(
            """INSERT INTO agent_runs (ticket_id, parent_run_id, agent, model, tool_use_id)
               VALUES (%s, %s, %s, %s, %s) RETURNING id""",
            (ticket_id, parent, agent, model, tool_use_id),
        ).fetchone()["id"]


def _text(blocks: Any) -> str:
    if isinstance(blocks, str):
        return blocks
    parts = []
    for b in blocks or []:
        if isinstance(b, dict) and b.get("type") == "text":
            parts.append(b.get("text", ""))
        elif isinstance(b, TextBlock):
            parts.append(b.text)
    return "\n".join(parts)


def _set_ticket(ticket_id: int, *, status: str | None = None, summary: str | None = None,
                started: bool = False) -> None:
    sets, params = [], []
    if status:
        sets.append("status = %s")
        params.append(status)
    if summary is not None:
        sets.append("summary = %s")
        params.append(summary)
    sets.append("started_at = now(), finished_at = NULL" if started else "finished_at = now()")
    with conn() as c:
        c.execute(f"UPDATE tickets SET {', '.join(sets)} WHERE id = %s", [*params, ticket_id])


def _finish_run(run_id: int, tally: TokenTally, cost: float, duration_ms: int | None, num_turns: int | None,
                result: str, output: str | None, session_id: str | None) -> None:
    with conn() as c:
        c.execute(
            """UPDATE agent_runs SET input_tokens = %s, output_tokens = %s, cache_read_tokens = %s,
                   cache_creation_tokens = %s, cost_usd = %s, duration_ms = %s, num_turns = %s, result = %s,
                   output = %s, session_id = %s, finished_at = now()
               WHERE id = %s""",
            (round(tally.input), round(tally.output), round(tally.cache_read), round(tally.cache_creation),
             round(cost, 6), duration_ms, num_turns, result, (output or "")[:8000], session_id, run_id),
        )
