"""Support desk dashboard: FastAPI + Jinja + HTMX (server-rendered, no SPA).

Single admin password (user `admin`, password from ADMIN_PASSWORD). Browsers sign in on /login and get a
signed session cookie; HTTP Basic still works for the API, scripts and headless screenshots.
Run: uvicorn app.web.main:app --reload
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

from app import approvals as approvals_service
from app.config import settings
from app.db import fetch_all, init_schema
from app.tools import store
from app.web import queries

HERE = Path(__file__).parent
log = logging.getLogger("desk.web")
security = HTTPBasic(realm="Lumen Home support desk", auto_error=False)

ADMIN_USER = "admin"
SESSION_COOKIE = "desk_session"
SESSION_TTL = 12 * 3600


# --------------------------------------------------------------------------- auth

def _session_key() -> bytes:
    # Derived from the password by default, so changing ADMIN_PASSWORD signs everyone out.
    secret = os.environ.get("SESSION_SECRET") or f"desk-session:{settings.admin_password}"
    return hashlib.sha256(secret.encode()).digest()


def _sign_session(now: float | None = None) -> str:
    expires = str(int((now or time.time()) + SESSION_TTL))
    return f"{expires}.{hmac.new(_session_key(), expires.encode(), hashlib.sha256).hexdigest()}"


def _valid_session(cookie: str | None) -> bool:
    if not cookie or "." not in cookie:
        return False
    expires, sig = cookie.split(".", 1)
    good = hmac.new(_session_key(), expires.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, good) and expires.isdigit() and int(expires) > time.time()


def _check_password(username: str, password: str) -> bool:
    ok_user = secrets.compare_digest(username.encode(), ADMIN_USER.encode())
    ok_pass = secrets.compare_digest(password.encode(), settings.admin_password.encode())
    return ok_user and ok_pass


def _safe_next(target: str | None) -> str:
    """Only local paths, so /login?next= can't be used as an open redirect."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return "/"


class LoginRequired(Exception):
    pass


def require_admin(request: Request,
                  creds: Annotated[HTTPBasicCredentials | None, Depends(security)]) -> str:
    if _valid_session(request.cookies.get(SESSION_COOKIE)):
        return ADMIN_USER
    if creds and _check_password(creds.username, creds.password):
        return creds.username
    if request.url.path.startswith("/api/") or creds:
        raise HTTPException(status_code=401, detail="Unauthorized", headers={"WWW-Authenticate": "Basic"})
    raise LoginRequired()


Admin = Annotated[str, Depends(require_admin)]

@asynccontextmanager
async def lifespan(_: FastAPI):
    init_schema()  # idempotent schema + migrations
    if settings.admin_password in ("", "change-me"):
        log.warning("ADMIN_PASSWORD is not set (using the default). Set it in .env before sharing the dashboard.")
    yield


app = FastAPI(title="Lumen Home Support Desk", docs_url=None, redoc_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")


@app.exception_handler(LoginRequired)
async def _login_required(request: Request, _: LoginRequired) -> Response:
    if request.headers.get("HX-Request") == "true":  # session expired mid-page: let HTMX do a full redirect
        return Response(status_code=401, headers={"HX-Redirect": "/login"})
    target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse(f"/login?next={quote(target, safe='/')}", status_code=303)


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


def _summary_md(text: str | None) -> Markup:
    """Agent summaries use a little Markdown (**bold**, "- " bullets). Escape first, then render only those."""
    html, bullets = [], []

    def flush() -> None:
        if bullets:
            html.append("<ul>" + "".join(f"<li>{b}</li>" for b in bullets) + "</ul>")
            bullets.clear()

    for line in (text or "").splitlines():
        line = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", str(escape(line.strip())))
        if line.startswith("- "):
            bullets.append(line[2:])
            continue
        flush()
        if line:
            html.append(f"<p>{line}</p>")
    flush()
    return Markup("".join(html))


templates.env.filters.update(money=_money, dur=_dur, ago=_ago, pretty=_pretty, short=_short, pct=_pct, num=_num,
                             summary_md=_summary_md)


def render(request: Request, name: str, **ctx: Any) -> HTMLResponse:
    ctx.setdefault("kill_on", store.kill_switch_on())
    ctx.setdefault("pending_total", queries.pending_count())
    ctx.setdefault("nav", "")
    return templates.TemplateResponse(request, name, ctx)


def is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


# --------------------------------------------------------------------------- login

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/") -> Response:
    if _valid_session(request.cookies.get(SESSION_COOKIE)):
        return RedirectResponse(_safe_next(next), status_code=303)
    return templates.TemplateResponse(request, "login.html", {"next": _safe_next(next), "error": None,
                                                              "username": ADMIN_USER})


@app.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request, username: Annotated[str, Form()] = "",
                       password: Annotated[str, Form()] = "", next: Annotated[str, Form()] = "/") -> Response:
    if not _check_password(username, password):
        await asyncio.sleep(0.5)  # slows down guessing
        return templates.TemplateResponse(
            request, "login.html", {"next": _safe_next(next), "error": "Wrong username or password.",
                                    "username": username}, status_code=401)
    resp = RedirectResponse(_safe_next(next), status_code=303)
    resp.set_cookie(SESSION_COOKIE, _sign_session(), max_age=SESSION_TTL, httponly=True, samesite="lax", path="/")
    return resp


@app.post("/logout")
def logout() -> RedirectResponse:
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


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
