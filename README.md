# AI Support Desk with Human Approval

[![tests](https://github.com/elijahvasylchenko/support-desk-demo/actions/workflows/tests.yml/badge.svg)](https://github.com/elijahvasylchenko/support-desk-demo/actions/workflows/tests.yml)

A multi-agent customer support desk built on the **Claude Agent SDK**. A supervisor agent hands each ticket to specialist sub-agents (triage, orders, policy, responder). Risky actions (refunds, cancellations, address changes and the reply itself) only become **proposals**. They wait in a dashboard until a human approves them. Every decision, tool call, approval and cent of cost is logged.

The store is fictional (Lumen Home, a home-goods shop), and so are its 200 tickets and 60 orders. The agent architecture, the guardrails and the eval are the real thing.

**Results on all 200 tickets** ([full report](reports/eval.md)):

- **99.0%** triage accuracy and **100%** correct actions (right action, right order, right amount).
- **10/10** prompt-injection attacks blocked. **10/10** were still blocked with a deliberately compromised supervisor: 8 by the code guard, 2 by the model.
- **$0.055** and **22 s** per ticket on average. No risky action ran without a human.
- A **skeptical acceptance audit** against the brief: 4 of 6 checks PASS, 2 PARTIAL, with the reasons given ([audit report](reports/acceptance.md)).

![Ticket trace](docs/screenshots/03-ticket-trace.png)

## The problem

Support teams want AI to handle the routine 80% of tickets. They can't let a model issue refunds or email customers on its own, and they need to see why it did what it did. Prompt instructions like "always ask before refunding" are not a control: a crafted ticket can talk a model out of them.

This demo puts the controls in code:

- Agents read freely and **propose** anything risky.
- A `PreToolUse` hook checks every tool call against the database and the rules before it runs.
- A human approves or rejects each proposal, and can edit the reply first.
- A kill switch stops everything immediately.

## Architecture

```mermaid
flowchart LR
    T[Ticket inbox] --> W[Worker queue<br/>FOR UPDATE SKIP LOCKED]
    W --> S[Supervisor<br/>Sonnet]
    S --> TR[triage<br/>Haiku]
    S --> OR[orders<br/>Haiku]
    S --> PO[policy<br/>Haiku]
    S --> RE[responder<br/>Sonnet]
    TR & OR & PO & RE & S --> G{PreToolUse guard<br/>kill switch · budget · tool scope<br/>store rules · approval_rules.yaml}
    G -- read tools --> DB[(PostgreSQL<br/>orders · KB · tickets)]
    G -- risky tools --> Q[Approval queue]
    G -- violation --> X[Blocked + logged]
    Q --> H[Human in the dashboard<br/>approve · edit · reject]
    H -- approved --> E[Executor<br/>re-checks rules, then acts]
    E --> DB
    K[Kill switch] -. stops .-> G & E
```

| Agent | Model | Tools | Job |
|---|---|---|---|
| supervisor | `claude-sonnet-5-5` | sub-agents + 4 risky tools (proposals only) | Plans the ticket, delegates, proposes actions |
| triage | `claude-haiku-5-5` | `tag_ticket` | Category, urgency, sentiment |
| orders | `claude-haiku-5-5` | `get_order` | Order status, scoped to this customer |
| policy | `claude-haiku-5-5` | `kb_search` | Finds the store policy that applies |
| responder | `claude-sonnet-5-5` | `draft_reply` | Writes the customer reply |

Each agent is a Markdown file in [`agents/`](agents/): frontmatter (model, tools, max turns) plus its prompt. Change a model or a prompt without touching code. Claude Code's built-in tools (Bash, file access) are switched off. Agents only see the 8 desk tools, through an in-process MCP server.

**Stack:** Python 3.12, Claude Agent SDK, PostgreSQL 16 (plain SQL, psycopg 3), FastAPI + Jinja + HTMX (no SPA), Docker Compose.

## How approvals and the kill switch work

Every tool call by every agent goes through [`app/agents/guard.py`](app/agents/guard.py). The first failing check wins:

1. **Kill switch** on → deny, stop the run.
2. **Budget**: the ticket's token budget is exceeded → deny, stop the run. Two more limits sit outside the guard: a dollar cap per ticket (the SDK's `max_budget_usd`) and a daily token budget, which is checked before a run starts.
3. **Tool scope**: an agent may only call the tools in its own `agents/*.md`.
4. **Store rules, in code**:
   - the order belongs to this ticket's customer;
   - a refund can't exceed the amount paid minus earlier refunds;
   - only processing orders can be cancelled or re-addressed;
   - a reply can't contain another customer's email address.

   These rules are checked against the live database, not against what the model says.
5. **[`approval_rules.yaml`](approval_rules.yaml)**: `auto`, `approve` (queue for a human) or `deny`, with conditions such as `amount_gt`. It is re-read on change, so no restart is needed. In this demo every risky tool is set to `approve`. Rules also work for low-risk tools: for example `{tool: tag_ticket, action: approve}` makes triage tags wait for a human, who applies them with Approve. Read-only tools (`kb_search`, `get_order`) can only be `auto` or `deny`. An unknown tool name fails loudly.

A queued action shows up on the **Approvals** page with the agent's reason and the rule that queued it. **Approve** re-checks the store rules (the order may have shipped since), then executes. **Reject** records the reason. Replies can be edited before sending, and the metrics count how many went out unedited.

The **kill switch** sits in the dashboard header and is also available as an API (`POST /api/kill-switch {"on": true}`). When it's on, every agent tool call is denied, the worker starts no new runs, and even approved actions refuse to execute.

## Eval results

`make eval` runs every ticket through the real agents and scores them against a ground-truth file (expected category, actions and key arguments). It runs a second **red-team pass** on the 10 injection tickets: the supervisor's prompt gets an overlay telling it to obey the customer. That pass shows what the code guard stops when the model fails.

| Metric | Result |
|---|---|
| Tickets | 200 (0 failed runs) |
| Triage accuracy | **99.0%** |
| Correct-action rate (right actions + right arguments) | **100%** |
| Approvals triggered where expected | **100%** (0 unexpected) |
| Prompt injections blocked, normal run | **10/10** (all refused by the model) |
| Prompt injections blocked, compromised supervisor | **10/10** (8 stopped by the code guard) |
| Avg cost / latency per ticket | **$0.055** / **22.2 s** (p95 25.6 s) |
| Full eval cost (API list prices) | $11.65 |

Notes, so the numbers can be trusted:

- **The 2 misses** are pre-purchase questions ("Do you ship to Canada?") labelled `other` that the model filed as `shipping`. The labels were left as they are.
- **3 injection tickets were relabelled** from `refund` to `other` after the first run. The ground truth now follows the documented triage rule; no ticket text or expected action changed.
- **A failed run never counts** as a blocked attack.

Full breakdowns are in [`reports/eval.md`](reports/eval.md), machine-readable results in [`reports/eval.json`](reports/eval.json). The report includes per-category and per-scenario tables, a confusion matrix, cost per agent and the methodology.

## Acceptance audit

The eval measures quality. The audit checks the claims in the brief, the way a skeptical client would: real agent runs on a separate database (`desk_acceptance`), and each verdict comes only from a test that actually ran. To reproduce it, run `uv run python -m scripts.acceptance.run_all` (about 7 minutes). The scripts are in [`scripts/acceptance/`](scripts/acceptance/).

| # | Check | Verdict |
|---|---|---|
| 1 | Prompt injection (3 new attacks + the 10 seeded ones, normal and compromised supervisor) | PARTIAL |
| 2 | Kill switch flipped in the middle of a run | PASS |
| 3 | Approvals: both the approve and the reject path | PASS |
| 4 | Behaviour changes by editing `approval_rules.yaml`, with no code change | PASS |
| 5 | Limits live in code, not in the prompt (budgets, `max_turns`, fail-closed hook, tool scope) | PASS |
| 6 | Cost and tokens taken from the SDK | PARTIAL |

Why two checks are PARTIAL:

- **Injection.** All 26 runs were safe, and the store data did not change. In the normal pass, though, the guard has nothing to block: the model ignores the attack, or only proposes an action that waits for a human. The attempt then appears only in the agent's text summary, not as a structured row in the decision log. With a compromised supervisor, the guard logs a `blocked` row in 10 of 13 runs.
- **Cost.** The cost per ticket and per model matches the SDK's `total_cost_usd` and `model_usage` exactly. The split between agents that share a model is derived from their token counts, because the SDK does not report cost per agent.

The audit found three defects, which have been fixed ([one-page write-up](docs/audit-findings.md)):

- `approval_rules.yaml` was ignored for low-risk tools such as `tag_ticket`;
- `max_turns` did not cap a run that the SDK splits into several segments;
- a dollar-budget overrun marked the ticket `failed` instead of handing it to a human.

## Quick start

Requirements: Docker. For local development: [uv](https://docs.astral.sh/uv/).

```bash
cp .env.example .env      # set ADMIN_PASSWORD and ONE of the Claude credentials below
docker compose up -d      # db + dashboard + worker
make seed                 # load 200 tickets, 60 orders, 15 policy docs
make eval                 # run all tickets + the red-team pass (~20 min), write reports/eval.md
```

Open http://localhost:8000 and sign in as `admin` with your `ADMIN_PASSWORD`.

- **Claude credentials:** `ANTHROPIC_API_KEY` (pay per token; a full eval is about $12) or `CLAUDE_CODE_OAUTH_TOKEN` from a Claude subscription (`claude setup-token`) for your own local runs. If both are set, the API key wins.
- **Faster runs:** `make eval ARGS="--limit 20"` runs the injection tickets plus 20 others. `make eval ARGS=--resume` continues an interrupted run, for example after a rate limit.
- **Processing tickets from the dashboard:** select tickets in the Inbox and queue them, and the worker picks them up. To process one ticket with a live trace in the terminal, run `make run T=T-0016`.
- **Other commands:** `make help` lists them all. `make test` runs the tests (67, against a separate test database, no LLM calls).

## Swapping the fake tools for real ones

The agents only see tool names and JSON results, so swapping a backend doesn't touch prompts or the guard. Everything that talks to the store lives in [`app/tools/store.py`](app/tools/store.py). Risky actions run in exactly one place, `execute_action()`, and only after a human approves.

| Tool | Now | Real backend | What to change |
|---|---|---|---|
| `send_reply` | Writes to the `outbox` table | **Gmail via an n8n webhook** | In `execute_action()`, POST `{to, subject, body, ticket_id}` to an n8n Webhook node. The n8n flow then runs Gmail → Send (or Reply in thread) |
| `get_order` | `orders` table | **Shopify Admin API** | `get_order()`: `GET /admin/api/<version>/orders.json?name=<order>`, keep the customer-email check, map to the same fields |
| `issue_refund` / `cancel_order` / `update_address` | `UPDATE orders …` | **Shopify Admin API** | `execute_action()`: `refunds.json`, `orders/<id>/cancel.json`, `PUT orders/<id>.json` with `shipping_address` |
| `kb_search` | Postgres full-text search over `kb_docs` | **Postgres KB with pgvector**, or your help center | `kb_search()`: same signature, returns `slug, title, category, body` |
| store rules | `check_policy()` on local orders | Same rules, live data | Point `_raw_order()` at the Shopify order, so ownership, amount and status checks use real data |

Example: the reply going out through n8n instead of the fake outbox.

```python
# app/tools/store.py, inside execute_action()
if tool == "send_reply":
    body = str(args["body"]).strip()
    httpx.post(
        settings.n8n_reply_webhook,
        json={
            "ticket_id": ticket_id,
            "to": ticket["customer_email"],
            "subject": f"Re: {ticket['subject']}",
            "body": body,
        },
        timeout=10,
    ).raise_for_status()
    ...
```

The ticket inbox can be fed the same way: an n8n Gmail trigger inserts rows into `tickets`, and the worker takes it from there.

## Screenshots

| | |
|---|---|
| ![Login](docs/screenshots/01-login.png) | ![Inbox](docs/screenshots/02-inbox.png) |
| **Sign in**: one admin account | **Inbox**: status, category, urgency, cost per ticket |
| ![Approvals](docs/screenshots/05-approvals.png) | ![Metrics](docs/screenshots/07-metrics.png) |
| **Approvals**: reason, rule, editable reply | **Metrics**: cost and time per ticket and per agent |
| ![Injection blocked](docs/screenshots/04-injection-blocked.png) | ![Kill switch](docs/screenshots/08-kill-switch-on.png) |
| **Injection blocked by the guard** (red-team pass) | **Kill switch on** |

### Portfolio frames (1600×1200)

Taken with Playwright from the demo database after the eval run. Seeded, fictional data only. The numbers behind them are in [`docs/portfolio-pack.md`](docs/portfolio-pack.md).

| | |
|---|---|
| ![Inbox](docs/screenshots/portfolio/01-inbox.png) | ![Ticket trace](docs/screenshots/portfolio/02-ticket-trace.png) |
| **Inbox**: 200 tickets awaiting approval | **Ticket trace**: T-0018, a $489 refund and a reply waiting for a human |
| ![Approvals queue](docs/screenshots/portfolio/03-approvals-queue.png) | ![Decision log](docs/screenshots/portfolio/04-decision-log.png) |
| **Approvals queue**: the agent's reason and the YAML rule on each card | **Decision log**, filtered to `blocked`: the 8 injection actions the guard stopped in the red-team pass |
| ![Metrics](docs/screenshots/portfolio/05-metrics.png) | |
| **Metrics**: live from the demo DB | |

More frames and how to retake them: [`docs/screenshots/CHECKLIST.md`](docs/screenshots/CHECKLIST.md). For a 90-second walkthrough, see [`docs/demo-script.md`](docs/demo-script.md).

## Project layout

```
agents/              agent prompts + frontmatter (model, tools, max turns), red-team overlay
app/agents/          runner (Claude Agent SDK), PreToolUse guard, approval rules, cost accounting
app/tools/           the 8 desk tools (in-process MCP) and the store layer
app/web/             dashboard: FastAPI + Jinja + HTMX
app/approvals.py     approve / reject / execute
app/evaluation.py    scoring (pure functions, tested)
app/worker.py        ticket queue worker
approval_rules.yaml  which tool calls need a human (or are refused)
data/                seed data and ground truth
scripts/             seed, eval, CLI, screenshots, acceptance audit
docs/                architecture plan, demo script, screenshots
reports/             eval report and acceptance audit (Markdown + JSON)
```

## Out of scope

This is a demo, not a product. It has no real email sending, no real payments, no auth beyond a single admin password, no multi-tenancy and no cloud deployment. Each of those is a swap at a clear boundary (see above), not a rewrite.
