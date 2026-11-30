"""Background worker: takes queued tickets and runs the agents on them.

- WORKER_CONCURRENCY tickets run in parallel (default 2).
- While the kill switch is ON nothing new starts (running tickets are stopped by the guard hook).
- Tickets stuck in 'processing' longer than STALE_MINUTES go back to the queue.

Run: python -m app.worker            (forever)
     python -m app.worker --drain    (exit when the queue is empty)
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys

from app.agents.runner import run_ticket
from app.db import init_schema
from app.tools import store

log = logging.getLogger("worker")

CONCURRENCY = int(os.environ.get("WORKER_CONCURRENCY", "2"))
POLL_SECONDS = float(os.environ.get("WORKER_POLL_SECONDS", "2"))
STALE_MINUTES = int(os.environ.get("STALE_MINUTES", "10"))


async def _slot(n: int, stop: asyncio.Event, drain: bool = False) -> None:
    while not stop.is_set():
        try:
            if await asyncio.to_thread(store.kill_switch_on):
                await asyncio.sleep(POLL_SECONDS)
                continue
            ticket_id = await asyncio.to_thread(store.claim_next_ticket)
            if ticket_id is None:
                if drain:
                    return
                await asyncio.sleep(POLL_SECONDS)
                continue
            log.info("slot %d: ticket %s started", n, ticket_id)
            out = await run_ticket(ticket_id)
            log.info("slot %d: ticket %s -> %s ($%.4f, %.1fs)", n, ticket_id, out.status,
                     out.cost_usd, out.duration_ms / 1000)
        except Exception:  # noqa: BLE001 - keep the worker alive
            log.exception("slot %d: unexpected error", n)
            await asyncio.sleep(POLL_SECONDS)


async def _janitor(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            if ids := await asyncio.to_thread(store.requeue_stale, STALE_MINUTES):
                log.warning("requeued stale tickets: %s", ids)
        except Exception:  # noqa: BLE001
            log.exception("janitor error")
        await asyncio.sleep(60)


async def main(drain: bool = False) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    await asyncio.to_thread(init_schema)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    log.info("worker started: concurrency=%d, stale after %d min", CONCURRENCY, STALE_MINUTES)
    if drain:
        await asyncio.gather(*(_slot(i + 1, stop, drain=True) for i in range(CONCURRENCY)))
        log.info("queue drained")
        return
    await asyncio.gather(_janitor(stop), *(_slot(i + 1, stop) for i in range(CONCURRENCY)))


if __name__ == "__main__":
    asyncio.run(main(drain="--drain" in sys.argv))
