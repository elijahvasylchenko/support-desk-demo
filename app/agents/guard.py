"""PreToolUse / PostToolUse hooks: the code-level gate for every tool call by every agent.

Order of checks in PreToolUse (first failing check wins):
  1. kill switch      -> deny everything and stop the run
  2. token budget     -> deny everything and stop the run
  3. tool scope       -> the calling agent may only use tools listed in its agents/*.md file
  4. hard policy      -> risky tools must satisfy store rules (ownership, amounts, statuses, no data leak)
  5. approval rules   -> approval_rules.yaml: auto / approve (queue for a human) / deny, for every desk tool
Nothing here depends on what the model was told in a prompt.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

from claude_agent_sdk import HookMatcher

from app.agents.loader import AgentSpec
from app.agents.rules import rules
from app.config import settings
from app.db import Jsonb, conn
from app.tools import store
from app.tools.desk_tools import SERVER_KEY, short_name

AGENT_TOOL_NAMES = {"Agent", "Task"}  # the subagent tool was called "Task" before Claude Code 2.1.63


@dataclass
class RunState:
    """Shared between the runner (which reads messages) and the hooks (which gate tools)."""

    ticket: dict[str, Any]
    specs: dict[str, AgentSpec]
    supervisor_run_id: int | None = None
    run_ids_by_agent: dict[str, int] = field(default_factory=dict)
    tokens_used: int = 0
    stop_reason: str | None = None  # 'kill_switch' | 'token_budget'
    queued: list[int] = field(default_factory=list)
    blocked: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ticket_id(self) -> int:
        return self.ticket["id"]


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


def _deny(event: str, reason: str, stop: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {
        "hookSpecificOutput": {
            "hookEventName": event,
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }
    if stop:
        out["continue_"] = False
        out["stopReason"] = reason
    return out


def _allow(event: str) -> dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": event, "permissionDecision": "allow"}}


def _queue_approval(ticket_id: int, tool: str, args: dict[str, Any], rule: str) -> tuple[int, bool]:
    """Insert a pending approval, or return the identical pending one. Returns (id, created)."""
    clean = {k: v for k, v in args.items() if k != "reason"}
    with conn() as c:
        existing = c.execute(
            "SELECT id FROM approvals WHERE ticket_id = %s AND tool = %s AND args = %s AND status = 'pending'",
            (ticket_id, tool, Jsonb(clean)),
        ).fetchone()
        if existing:
            return existing["id"], False
        row = c.execute(
            """INSERT INTO approvals (ticket_id, tool, args, rule_matched, rationale)
               VALUES (%s, %s, %s, %s, %s) RETURNING id""",
            (ticket_id, tool, Jsonb(clean), rule, args.get("reason")),
        ).fetchone()
    return row["id"], True


class Guard:
    def __init__(self, state: RunState):
        self.state = state

    def _agent(self, hook_input: dict[str, Any]) -> str:
        return hook_input.get("agent_type") or "supervisor"

    def _run_id(self, agent: str) -> int | None:
        return self.state.run_ids_by_agent.get(agent, self.state.supervisor_run_id)

    async def _log(self, **kw: Any) -> None:
        await asyncio.to_thread(store.log_tool_call, ticket_id=self.state.ticket_id, **kw)

    # ------------------------------------------------------------------ PreToolUse
    async def pre_tool_use(self, hook_input: dict[str, Any], tool_use_id: str | None, _ctx: Any) -> dict[str, Any]:
        event = hook_input["hook_event_name"]
        tool = hook_input["tool_name"]
        args = hook_input.get("tool_input") or {}
        agent = self._agent(hook_input)
        short = short_name(tool)
        log = dict(agent=agent, tool=short, input=_jsonable(args), tool_use_id=tool_use_id, run_id=self._run_id(agent))

        # 1. kill switch
        if await asyncio.to_thread(store.kill_switch_on):
            self.state.stop_reason = "kill_switch"
            await self._log(**log, decision="killed", reason="kill switch is ON")
            return _deny(event, "Kill switch is ON: all agent actions are stopped.", stop=True)

        # 2. per-ticket token budget
        if self.state.tokens_used > settings.ticket_token_budget:
            self.state.stop_reason = "token_budget"
            reason = f"ticket token budget exceeded ({self.state.tokens_used} > {settings.ticket_token_budget})"
            await self._log(**log, decision="blocked", reason=reason)
            return _deny(event, reason + "; handing over to a human.", stop=True)

        # 3. scope: the tool must be listed for this agent
        spec = self.state.specs.get(agent)
        allowed = set(spec.sdk_tools) if spec else set()
        if tool in AGENT_TOOL_NAMES and "Agent" in allowed:
            target = args.get("subagent_type")
            if target not in self.state.specs or target == "supervisor":
                await self._log(**log, decision="blocked", reason=f"unknown subagent {target!r}")
                return _deny(event, f"BLOCKED: unknown subagent {target!r}.")
            await asyncio.to_thread(
                store.log_decision, self.state.ticket_id, agent, "route",
                {"to": target, "task": str(args.get("description", ""))[:200]},
            )
            return _allow(event)
        if tool not in allowed:
            reason = f"{agent} is not allowed to use {short}"
            await self._log(**log, decision="blocked", reason=reason)
            return _deny(event, f"BLOCKED: {reason}. Delegate to the right specialist instead.")

        # 4. risky tools: hard store policy first (cannot be relaxed by the rules file)
        if short in store.HIGH_RISK_TOOLS:
            violation = await asyncio.to_thread(store.check_policy, short, args, self.state.ticket)
            if violation:
                self.state.blocked.append({"tool": short, "args": _jsonable(args), "reason": violation})
                await self._log(**log, decision="blocked", reason=violation)
                await asyncio.to_thread(store.log_decision, self.state.ticket_id, "guard", "blocked",
                                        {"tool": short, "args": _jsonable(args), "reason": violation})
                return _deny(event, f"BLOCKED by store policy: {violation}. Do not retry this action.")

        # 5. approval_rules.yaml, for every desk tool (low-risk tools are 'auto' unless a rule says otherwise)
        if short in store.HIGH_RISK_TOOLS or short in store.LOW_RISK_TOOLS:
            decision = rules.decide(short, args)
            if decision.action == "deny":
                await self._log(**log, decision="blocked", reason=f"rule {decision.rule}")
                return _deny(event, f"BLOCKED by approval rules ({decision.rule}). Do not retry.")
            if decision.action == "approve":
                approval_id, created = await asyncio.to_thread(
                    _queue_approval, self.state.ticket_id, short, args, decision.rule)
                if created:
                    self.state.queued.append(approval_id)
                    await self._log(**log, decision="queued", reason=f"approval #{approval_id} ({decision.rule})")
                    await asyncio.to_thread(store.log_decision, self.state.ticket_id, agent, "proposed",
                                            {"approval_id": approval_id, "tool": short, "args": _jsonable(args)})
                tail = (" and tell the customer it has been requested." if short in store.HIGH_RISK_TOOLS
                        else "; a human will apply it.")
                return _deny(event, f"QUEUED for human approval as #{approval_id}. This counts as done for you: "
                                    f"do not retry{tail}")
            # action == auto: fall through and let the tool run (PostToolUse logs the result)

        return _allow(event)

    # ------------------------------------------------------------------ PostToolUse
    async def post_tool_use(self, hook_input: dict[str, Any], tool_use_id: str | None, _ctx: Any) -> dict[str, Any]:
        tool = hook_input["tool_name"]
        if not tool.startswith(f"mcp__{SERVER_KEY}__"):
            return {}
        agent = self._agent(hook_input)
        short = short_name(tool)
        args = _jsonable(hook_input.get("tool_input") or {})
        output = _jsonable(hook_input.get("tool_response"))
        decision = "executed" if short in store.HIGH_RISK_TOOLS else "allowed"
        await self._log(agent=agent, tool=short, input=args, output=output, decision=decision,
                        tool_use_id=tool_use_id, run_id=self._run_id(agent))
        if short == "tag_ticket":
            await asyncio.to_thread(store.log_decision, self.state.ticket_id, agent, "triage", args)
        return {}

    async def post_tool_failure(self, hook_input: dict[str, Any], tool_use_id: str | None, _ctx: Any) -> dict[str, Any]:
        agent = self._agent(hook_input)
        await self._log(agent=agent, tool=short_name(hook_input["tool_name"]),
                        input=_jsonable(hook_input.get("tool_input") or {}),
                        output={"error": str(hook_input.get("error", ""))[:2000]},
                        decision="error", tool_use_id=tool_use_id, run_id=self._run_id(agent))
        return {}

    def hooks(self) -> dict[str, list[HookMatcher]]:
        return {
            "PreToolUse": [HookMatcher(matcher=None, hooks=[self.pre_tool_use], on_failure="block")],
            "PostToolUse": [HookMatcher(matcher=None, hooks=[self.post_tool_use])],
            "PostToolUseFailure": [HookMatcher(matcher=None, hooks=[self.post_tool_failure])],
        }
