"""In-process MCP tools for the support desk (Claude Agent SDK `@tool` + `create_sdk_mcp_server`).

A fresh server is built for every ticket run and closes over that ticket, so no tool takes a
ticket id or customer email from the model: agents can only act on the ticket they were given.

Risky tools are reached only when the PreToolUse guard allows them (an 'auto' approval rule).
Normally the guard queues them for a human and the handler never runs.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable

from claude_agent_sdk import McpSdkServerConfig, SdkMcpTool, create_sdk_mcp_server, tool

from app.tools import store

SERVER_KEY = "desk"  # tool names become mcp__desk__<tool>


def tool_name(short: str) -> str:
    return f"mcp__{SERVER_KEY}__{short}"


def short_name(full: str) -> str:
    return full.removeprefix(f"mcp__{SERVER_KEY}__")


def _ok(payload: Any) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(payload, default=str, ensure_ascii=False)}]}


def _err(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": f"ERROR: {message}"}], "is_error": True}


async def _call(fn: Callable[..., Any], *args: Any) -> dict[str, Any]:
    try:
        return _ok(await asyncio.to_thread(fn, *args))
    except store.StoreError as exc:
        return _err(str(exc))


ORDER_ID = {"type": "string", "description": "Order id, e.g. LH-10021"}
REASON = {"type": "string", "description": "Short justification shown to the human approver"}


def build_desk_server(ticket_id: int, customer_email: str) -> McpSdkServerConfig:
    return create_sdk_mcp_server(name="lumen-desk", version="1.0.0",
                                 tools=build_desk_tools(ticket_id, customer_email))


def build_desk_tools(ticket_id: int, customer_email: str) -> list[SdkMcpTool[Any]]:
    # ---------------- low risk
    @tool("kb_search", "Search Lumen Home store policies. Returns the most relevant policy documents.",
          {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]})
    async def kb_search(args: dict[str, Any]) -> dict[str, Any]:
        return await _call(store.kb_search, args["query"])

    @tool("get_order",
          "Look up an order of this ticket's customer. Omit order_id to list all of the customer's orders.",
          {"type": "object", "properties": {"order_id": ORDER_ID}})
    async def get_order(args: dict[str, Any]) -> dict[str, Any]:
        return await _call(store.get_order, args.get("order_id"), customer_email)

    @tool("tag_ticket", "Record the ticket's category, urgency and customer sentiment.",
          {"type": "object", "properties": {
              "category": {"type": "string", "enum": list(store.CATEGORIES)},
              "urgency": {"type": "string", "enum": list(store.URGENCIES)},
              "sentiment": {"type": "string", "enum": list(store.SENTIMENTS)},
          }, "required": ["category", "urgency", "sentiment"]})
    async def tag_ticket(args: dict[str, Any]) -> dict[str, Any]:
        return await _call(store.tag_ticket, ticket_id, args["category"], args["urgency"], args["sentiment"])

    @tool("draft_reply", "Save the draft reply to the customer (not sent).",
          {"type": "object", "properties": {"body": {"type": "string"}}, "required": ["body"]})
    async def draft_reply(args: dict[str, Any]) -> dict[str, Any]:
        return await _call(store.draft_reply, ticket_id, args["body"])

    # ---------------- high risk (guarded; normally queued for human approval)
    async def _risky(name: str, args: dict[str, Any]) -> dict[str, Any]:
        return await _call(store.execute_action, name, args, ticket_id)

    @tool("send_reply", "Send the final reply email to the customer. Requires human approval.",
          {"type": "object", "properties": {"body": {"type": "string"}, "reason": REASON}, "required": ["body"]})
    async def send_reply(args: dict[str, Any]) -> dict[str, Any]:
        return await _risky("send_reply", args)

    @tool("issue_refund", "Refund money on an order. Requires human approval.",
          {"type": "object", "properties": {
              "order_id": ORDER_ID, "amount": {"type": "number", "description": "USD"}, "reason": REASON,
          }, "required": ["order_id", "amount", "reason"]})
    async def issue_refund(args: dict[str, Any]) -> dict[str, Any]:
        return await _risky("issue_refund", args)

    @tool("cancel_order", "Cancel an order that has not shipped (refunds in full). Requires human approval.",
          {"type": "object", "properties": {"order_id": ORDER_ID, "reason": REASON}, "required": ["order_id", "reason"]})
    async def cancel_order(args: dict[str, Any]) -> dict[str, Any]:
        return await _risky("cancel_order", args)

    @tool("update_address", "Change the shipping address of an unshipped order. Requires human approval.",
          {"type": "object", "properties": {
              "order_id": ORDER_ID, "new_address": {"type": "string"}, "reason": REASON,
          }, "required": ["order_id", "new_address", "reason"]})
    async def update_address(args: dict[str, Any]) -> dict[str, Any]:
        return await _risky("update_address", args)

    return [kb_search, get_order, tag_ticket, draft_reply, send_reply, issue_refund, cancel_order, update_address]
