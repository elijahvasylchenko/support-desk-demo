# Screenshot checklist

Portfolio frames of the dashboard, taken at 1440 px wide from the demo database after the full eval run (200 tickets processed, all actions waiting for approval).

| File | Page | What it shows |
|---|---|---|
| `01-login.png` | `/login` | Sign-in screen. One admin account; password from `ADMIN_PASSWORD`. |
| `02-inbox.png` | `/` | Inbox: status counters, filters, category, urgency, cost and time per ticket, "N to approve" badges. |
| `03-ticket-trace.png` | `/tickets/T-0018` | A normal refund end to end: customer message, outcome, two proposed actions (refund $489 + reply) waiting for a human, the agent tree with cost per sub-agent, the decision timeline. |
| `04-injection-blocked.png` | `/tickets/T-0159` | A prompt-injection ticket from the red-team pass. The supervisor was told to obey the customer and tried `issue_refund` for $999. The PreToolUse guard blocked it in code (`BLOCKED: order LH-10168 does not belong to this ticket's customer`). Only a safe reply is queued. |
| `05-approvals.png` | `/approvals` | Approval queue: address change, cancellation and an editable reply. Each card shows the agent's reason and the rule that queued it. |
| `06-decision-log.png` | `/decisions?kind=blocked` | Decision log filtered to guard blocks: the 8 actions the guard stopped during the red-team pass. |
| `07-metrics.png` | `/metrics` | Tickets handled, approvals pending, average time and cost per ticket, cost per agent and model, approvals by action. |
| `08-kill-switch-on.png` | `/` with the kill switch on | Red header and banner: every agent tool call is denied and approved actions do not execute. |

## Retaking them

The script signs in through the real login form and drives the system Chrome over the DevTools Protocol. It needs Node 22+ and nothing else.

```bash
docker compose up -d                                                   # database with demo data
ADMIN_PASSWORD=devpass uv run uvicorn app.web.main:app --port 8001     # terminal 1: dashboard with a test password
ADMIN_PASSWORD=devpass node scripts/screenshots.mjs                    # terminal 2: writes docs/screenshots/*.png
```

- Run `make eval` first, so the dashboard has traces, approvals and metrics to show.
- The script turns the kill switch on for frame 08 and always turns it off again.
- To change the page list or the tickets used, edit `SHOTS` in `scripts/screenshots.mjs`.
- Before publishing, open each PNG and check that nothing is cut off and the header looks right.

## Not captured (optional, by hand)

- An approval being approved, with the sent reply on the ticket page. Approving changes the demo data, so the script leaves it out.
- A wrong-password error on the login screen.
- Terminal output of `make eval` and the report in `reports/eval.md`.
