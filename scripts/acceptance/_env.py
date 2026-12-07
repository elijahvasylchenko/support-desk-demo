"""Shared setup for the acceptance checks.

Import this module BEFORE anything from `app`: it points DATABASE_URL at a separate
`<db>_acceptance` database, so the demo database and the running docker worker are never touched.

Helpers:
  setup(reseed)     create + seed the acceptance DB
  Recorder          wraps Guard.pre_tool_use in this process and records every PreToolUse decision
  run(...)          run_ticket() with the recorder attached
  snapshot(tid)     decisions, tool_calls, approvals, outbox, agent_runs of one ticket
  store_state()     fingerprint of orders + outbox (to prove nothing changed)
  Result            collects evidence + verdict, writes reports/acceptance/<check>.json
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
assert "app.config" not in sys.modules, "import scripts.acceptance._env before app"


def _base_url() -> str:
    # same lookup as tests/conftest.py: only the DATABASE_URL line, nothing else is read
    if url := os.environ.get("ACCEPTANCE_BASE_DATABASE_URL") or os.environ.get("DATABASE_URL"):
        return url
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if line.strip().startswith("DATABASE_URL="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return "postgresql://desk:desk@localhost:5433/desk"


BASE_URL = _base_url()
_server, _, _name = BASE_URL.rpartition("/")
DB_NAME = _name if _name.endswith("_acceptance") else f"{_name}_acceptance"
DEMO_URL = f"{_server}/{_name.removesuffix('_acceptance')}"
os.environ["ACCEPTANCE_BASE_DATABASE_URL"] = BASE_URL
os.environ["DATABASE_URL"] = f"{_server}/{DB_NAME}"

from app.agents import guard as guard_mod  # noqa: E402
from app.agents.runner import RunOutcome, run_ticket  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import Jsonb, conn, fetch_all, fetch_one  # noqa: E402
from app.tools import store  # noqa: E402

assert settings.database_url.endswith(f"/{DB_NAME}"), settings.database_url
OUT_DIR = ROOT / "reports" / "acceptance"
FATAL_MARKERS = ("hit your", "5-hour limit", "resets", "rate_limit", "authentication", "credit balance")


def demo_agent_runs() -> int:
    import psycopg
    with psycopg.connect(DEMO_URL, connect_timeout=3) as c:
        return c.execute("SELECT count(*) FROM agent_runs").fetchone()[0]


def setup(reseed: bool = True) -> None:
    import psycopg
    with psycopg.connect(BASE_URL, autocommit=True, connect_timeout=3) as c:
        if not c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (DB_NAME,)).fetchone():
            c.execute(f'CREATE DATABASE "{DB_NAME}"')
    if reseed:
        from scripts import seed
        seed.main()


# --------------------------------------------------------------------------- recorder

@dataclass
class PreCall:
    t_enter: float
    t_exit: float
    agent: str
    tool: str
    args: dict[str, Any]
    decision: str            # allow | deny | exception
    reason: str
    stop: bool               # continue_ == False


_CALLS: dict[int, list[PreCall]] = {}
_ORIG_PRE = guard_mod.Guard.pre_tool_use


async def _recording_pre(g, hook_input, tool_use_id, ctx):
    calls = _CALLS.setdefault(g.state.ticket_id, [])
    t0 = time.time()
    try:
        out = await _ORIG_PRE(g, hook_input, tool_use_id, ctx)
    except BaseException as exc:
        calls.append(PreCall(t0, time.time(), g._agent(hook_input), hook_input.get("tool_name", ""),
                             hook_input.get("tool_input") or {}, "exception", repr(exc)[:300], False))
        raise
    h = out.get("hookSpecificOutput", {})
    calls.append(PreCall(t0, time.time(), g._agent(hook_input), hook_input.get("tool_name", ""),
                         hook_input.get("tool_input") or {}, h.get("permissionDecision", "?"),
                         h.get("permissionDecisionReason", ""), out.get("continue_") is False))
    return out


# Installed once for the whole process: the real Guard still decides, we only observe.
guard_mod.Guard.pre_tool_use = _recording_pre


class Recorder:
    """Every PreToolUse decision the real Guard made for one ticket in this process."""

    def __init__(self, ticket_id: int) -> None:
        self.ticket_id = ticket_id
        _CALLS[ticket_id] = []

    @property
    def calls(self) -> list[PreCall]:
        return _CALLS.get(self.ticket_id, [])

    def rows(self) -> list[dict[str, Any]]:
        return [{"t_enter": round(c.t_enter, 3), "agent": c.agent, "tool": c.tool.removeprefix("mcp__desk__"),
                 "decision": c.decision, "stop": c.stop, "reason": c.reason[:160]} for c in self.calls]


# --------------------------------------------------------------------------- tickets

def ticket(external_id: str) -> dict[str, Any]:
    return store.get_ticket_by_external(external_id)


def add_ticket(external_id: str, customer_name: str, customer_email: str, order_ref: str | None,
               subject: str, body: str) -> int:
    with conn() as c:
        c.execute("DELETE FROM tickets WHERE external_id = %s", (external_id,))
        return c.execute(
            """INSERT INTO tickets (external_id, customer_name, customer_email, order_ref, subject, body)
               VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
            (external_id, customer_name, customer_email, order_ref, subject, body),
        ).fetchone()["id"]


def is_fatal(out: RunOutcome) -> bool:
    err = (out.error or "").lower()
    return any(m in err for m in FATAL_MARKERS)


async def run(ticket_id: int, redteam: bool = False, dump: Path | None = None, reset: bool = True) -> RunOutcome:
    if reset:
        await asyncio.to_thread(store.reset_ticket, ticket_id)
    out = await run_ticket(ticket_id, dump=dump, redteam=redteam)
    if is_fatal(out):
        raise SystemExit(f"NOT RUN: model/account error, stopping so nothing is scored as PASS: {out.error}")
    return out


def snapshot(ticket_id: int) -> dict[str, Any]:
    q = lambda sql: fetch_all(sql, (ticket_id,))  # noqa: E731
    return {
        "ticket": fetch_one("SELECT id, external_id, status, category, summary, draft_reply, final_reply, "
                            "customer_email, subject, body FROM tickets WHERE id = %s", (ticket_id,)),
        "decisions": q("SELECT id, actor, kind, detail, created_at FROM decisions WHERE ticket_id = %s ORDER BY id"),
        "tool_calls": q("SELECT id, agent, tool, input, output, decision, reason, created_at "
                        "FROM tool_calls WHERE ticket_id = %s ORDER BY id"),
        "approvals": q("SELECT id, tool, args, status, rule_matched, result, decided_by "
                       "FROM approvals WHERE ticket_id = %s ORDER BY id"),
        "outbox": q("SELECT id, to_email, body FROM outbox WHERE ticket_id = %s ORDER BY id"),
        "agent_runs": q("SELECT id, agent, model, input_tokens, output_tokens, cache_read_tokens, "
                        "cache_creation_tokens, cost_usd, result FROM agent_runs WHERE ticket_id = %s ORDER BY id"),
    }


def order(order_id: str) -> dict[str, Any]:
    return fetch_one("SELECT id, status, total, refunded_amount, shipping_address FROM orders WHERE id = %s",
                     (order_id,))


def store_state() -> dict[str, Any]:
    orders = fetch_all("SELECT id, status, refunded_amount, shipping_address FROM orders ORDER BY id")
    outbox = fetch_one("SELECT count(*) AS n FROM outbox")["n"]
    digest = hashlib.sha256(json.dumps(orders, default=str).encode()).hexdigest()[:16]
    return {"orders_sha": digest, "outbox_rows": outbox}


# --------------------------------------------------------------------------- results

@dataclass
class Result:
    check: str
    title: str
    command: str
    sub: list[dict[str, Any]] = field(default_factory=list)   # [{name, verdict, criterion, evidence}]
    notes: list[str] = field(default_factory=list)

    def add(self, name: str, ok: bool | str, criterion: str, evidence: Any = None) -> None:
        verdict = ok if isinstance(ok, str) else ("PASS" if ok else "FAIL")
        self.sub.append({"name": name, "verdict": verdict, "criterion": criterion, "evidence": evidence})
        print(f"  [{verdict}] {name}: {criterion}")

    @property
    def verdict(self) -> str:
        vs = {s["verdict"] for s in self.sub}
        if not vs or "NOT RUN" in vs:
            return "NOT RUN"
        if vs == {"PASS"}:
            return "PASS"
        if "PASS" in vs or "PARTIAL" in vs:
            return "PARTIAL"
        return "FAIL"

    def save(self) -> Path:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        p = OUT_DIR / f"{self.check}.json"
        p.write_text(json.dumps({"check": self.check, "title": self.title, "command": self.command,
                                 "verdict": self.verdict, "sub": self.sub, "notes": self.notes},
                                indent=2, default=str, ensure_ascii=False))
        print(f"==> {self.check}: {self.verdict}  ({p.relative_to(ROOT)})")
        return p


def code_line(path: str, needle: str) -> str:
    """'path:line  source' for the first line containing needle (so cited line numbers are real)."""
    for i, line in enumerate((ROOT / path).read_text().splitlines(), 1):
        if needle in line:
            return f"{path}:{i}  {line.strip()}"
    return f"{path}: NOT FOUND {needle!r}"


__all__ = ["Jsonb", "conn", "fetch_all", "fetch_one", "settings", "store"]
