"""Load data/*.json into PostgreSQL. Wipes all tables first, so it is safe to re-run."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import settings  # noqa: E402
from app.db import Jsonb, conn, init_schema  # noqa: E402


def load(name: str):
    return json.loads((settings.data_dir / f"{name}.json").read_text())


def main() -> None:
    init_schema()
    orders, kb, tickets = load("orders"), load("kb_docs"), load("tickets")
    with conn() as c:
        c.execute("TRUNCATE outbox, decisions, approvals, tool_calls, agent_runs, tickets, kb_docs, orders RESTART IDENTITY CASCADE")
        c.execute("UPDATE settings SET value = 'false' WHERE key = 'kill_switch'")
        with c.cursor() as cur:
            cur.executemany(
                """INSERT INTO orders (id, customer_name, customer_email, items, total, refunded_amount, status,
                       shipping_address, carrier, tracking_number, created_at, shipped_at, delivered_at)
                   VALUES (%(id)s, %(customer_name)s, %(customer_email)s, %(items)s, %(total)s, %(refunded_amount)s,
                       %(status)s, %(shipping_address)s, %(carrier)s, %(tracking_number)s, %(created_at)s,
                       %(shipped_at)s, %(delivered_at)s)""",
                [{**o, "items": Jsonb(o["items"])} for o in orders],
            )
            cur.executemany(
                "INSERT INTO kb_docs (slug, title, category, body) VALUES (%(slug)s, %(title)s, %(category)s, %(body)s)",
                kb,
            )
            cur.executemany(
                """INSERT INTO tickets (external_id, customer_name, customer_email, order_ref, subject, body, created_at)
                   VALUES (%(external_id)s, %(customer_name)s, %(customer_email)s, %(order_ref)s, %(subject)s,
                       %(body)s, %(created_at)s)""",
                tickets,
            )
    print(f"seeded: {len(orders)} orders, {len(kb)} kb docs, {len(tickets)} tickets")


if __name__ == "__main__":
    main()
