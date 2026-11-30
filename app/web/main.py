"""Support desk dashboard: FastAPI + Jinja + HTMX (server-rendered, no SPA).

Single admin password (HTTP Basic, user `admin`, password from ADMIN_PASSWORD).
Run: uvicorn app.web.main:app --reload
"""

from __future__ import annotations

import json
import secrets
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app import approvals as approvals_service
from app.config import settings
from app.db import fetch_all, init_schema
from app.tools import store
from app.web import queries

HERE = Path(__file__).parent
security = HTTPBasic(realm="Lumen Home support desk")


def require_admin(creds: Annotated[HTTPBasicCredentials, Depends(security)]) -> str:
    ok_user = secrets.compare_digest(creds.username.encode(), b"admin")
    ok_pass = secrets.compare_digest(creds.password.encode(), settings.admin_password.encode())
    if not (ok_user and ok_pass):
        raise HTTPException(status_code=401, detail="Unauthorized", headers={"WWW-Authenticate": "Basic"})
    return creds.username


Admin = Annotated[str, Depends(require_admin)]

@asynccontextmanager
async def lifespan(_: FastAPI):
    init_schema()  # idempotent schema + migrations
    yield


app = FastAPI(title="Lumen Home Support Desk", docs_url=None, redoc_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")


# --------------------------------------------------------------------------- template helpers

def _money(v: Any, digits: int = 4) -> str:
    if v is None:
        return "–"
    return f"${float(v):,.{digits}f}"


def _dur(ms: Any) -> str:
    if ms is None:
        return "–"
    s = float(ms) / 1000
    return f"{s:.1f}s" if s < 120 else f"{s / 60:.1f}m"


def _ago(ts: datetime | None) -> str:
    if ts is None:
        return "–"
    secs = (datetime.now(ts.tzinfo) - ts).total_seconds()
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= n:
            return f"{int(secs // n)}{unit} ago"
    return "just now"


def _pretty(v: Any) -> str:
    def default(o: Any) -> Any:
        return float(o) if isinstance(o, Decimal) else str(o)
    return json.dumps(v, indent=2, ensure_ascii=False, default=default)


def _short(v: Any, n: int = 90) -> str:
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
    return s if len(s) <= n else s[: n - 1] + "…"


def _pct(v: Any) -> str:
    return "–" if v is None else f"{float(v) * 100:.0f}%"


def _num(v: Any) -> str:
    return "–" if v is None else f"{float(v):,.0f}"


templates.env.filters.update(money=_money, dur=_dur, ago=_ago, pretty=_pretty, short=_short, pct=_pct, num=_num)


def render(request: Request, name: str, **ctx: Any) -> HTMLResponse:
    ctx.setdefault("kill_on", store.kill_switch_on())
    ctx.setdefault("pending_total", queries.pending_count())
    ctx.setdefault("nav", "")
    return templates.TemplateResponse(request, name, ctx)


def is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


# --------------------------------------------------------------------------- pages

@app.get("/", response_class=HTMLResponse)
def inbox(request: Request, _: Admin, status: str = "", category: str = "", q: str = "") -> HTMLResponse:
    ctx = dict(
        tickets=queries.inbox(status or None, category or None, q or None),
        counts=queries.status_counts(), status=status, category=category, q=q,
        statuses=queries.TICKET_STATUSES, categories=queries.CATEGORIES, nav="inbox",
    )
    if is_htmx(request) and request.headers.get("HX-Target") == "inbox-body":
        return render(request, "partials/inbox_rows.html", **ctx)
    return render(request, "inbox.html", **ctx)


@app.post("/tickets/queue", response_class=HTMLResponse)
def queue_tickets(request: Request, _: Admin, ids: Annotated[list[str] | None, Form()] = None,
                  next_n: Annotated[int | None, Form()] = None) -> RedirectResponse:
    if next_n:
        rows = fetch_all("SELECT id FROM tickets WHERE status = 'new' ORDER BY id LIMIT %s", (next_n,))
        store.queue_tickets([r["id"] for r in rows], actor="human:admin")
    elif ids:
        rows = fetch_all("SELECT id FROM tickets WHERE external_id = ANY(%s)", (ids,))
        store.queue_tickets([r["id"] for r in rows], actor="human:admin")
    return RedirectResponse(request.headers.get("referer") or "/", status_code=303)


@app.get("/tickets/{external_id}", response_class=HTMLResponse)
def ticket(request: Request, external_id: str, _: Admin) -> HTMLResponse:
    detail = queries.ticket_detail(external_id)
    if not detail:
        raise HTTPException(404, "ticket not found")
    name = "partials/ticket_body.html" if is_htmx(request) else "ticket.html"
    return render(request, name, d=detail, nav="inbox")


@app.get("/approvals", response_class=HTMLResponse)
def approvals_page(request: Request, _: Admin, show: str = "pending") -> HTMLResponse:
    return render(request, "approvals.html", items=queries.approvals_queue(show), show=show, nav="approvals")


@app.post("/approvals/{approval_id}/{action}", response_class=HTMLResponse)
def decide(request: Request, approval_id: int, action: str, user: Admin,
           body: Annotated[str | None, Form()] = None, note: Annotated[str | None, Form()] = None) -> HTMLResponse:
    error = None
    try:
        if action == "approve":
            a = queries.approval(approval_id)
            edits = {"body": body.replace("\r\n", "\n").strip()} if (a and a["tool"] == "send_reply" and body) else None
            approvals_service.approve(approval_id, actor=user, edited_args=edits)
        elif action == "reject":
            approvals_service.reject(approval_id, actor=user, note=note or None)
        else:
            raise HTTPException(400, "unknown action")
    except approvals_service.ApprovalError as exc:
        error = str(exc)
    return render(request, "partials/approval_card.html", a=queries.approval(approval_id), error=error)


@app.get("/decisions", response_class=HTMLResponse)
def decisions_page(request: Request, _: Admin, kind: str = "", actor: str = "", ticket: str = "") -> HTMLResponse:
    ctx = dict(rows=queries.decisions(kind or None, actor or None, ticket or None), kind=kind, actor=actor,
               ticket=ticket, kinds=queries.DECISION_KINDS, actors=queries.decision_actors(), nav="decisions")
    if is_htmx(request) and request.headers.get("HX-Target") == "decision-rows":
        return render(request, "partials/decision_rows.html", **ctx)
    return render(request, "decisions.html", **ctx)


@app.get("/metrics", response_class=HTMLResponse)
def metrics_page(request: Request, _: Admin) -> HTMLResponse:
    return render(request, "metrics.html", m=queries.metrics(), nav="metrics")


# --------------------------------------------------------------------------- kill switch

@app.post("/kill-switch", response_class=HTMLResponse)
def toggle_kill(request: Request, user: Admin) -> HTMLResponse:
    store.set_kill_switch(not store.kill_switch_on(), actor=f"human:{user}")
    return render(request, "partials/kill_switch.html")


@app.get("/api/kill-switch")
def kill_status(_: Admin) -> JSONResponse:
    return JSONResponse({"on": store.kill_switch_on()})


@app.post("/api/kill-switch")
async def kill_set(request: Request, user: Admin) -> JSONResponse:
    payload = await request.json()
    if not isinstance(payload.get("on"), bool):
        raise HTTPException(422, 'body must be {"on": true|false}')
    store.set_kill_switch(payload["on"], actor=f"api:{user}")
    return JSONResponse({"on": store.kill_switch_on()})


@app.get("/healthz")
def health() -> dict[str, str]:
    return {"status": "ok"}
