"""Evaluate the support desk on the seed set and write reports/eval.md + reports/eval.json.

  python scripts/eval.py                  full run: reseed, 200 tickets + red-team pass on the 10 injections
  python scripts/eval.py --limit 20       quick run: the 10 injections + 20 tickets spread over all scenarios
  python scripts/eval.py --resume         continue the latest run (after a rate limit or Ctrl-C)
  python scripts/eval.py --tickets T-0016,T-0159 --no-reseed

Runs go straight through run_ticket() (not the worker queue). Results are appended to
reports/runs/<run_id>/results.jsonl as they finish, so a run can always be resumed.
Risky actions are only queued for approval and never executed, so the store state stays stable.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import evaluation as ev  # noqa: E402
from app.agents.loader import load_agents  # noqa: E402
from app.agents.runner import run_ticket  # noqa: E402
from app.config import ROOT, settings  # noqa: E402
from app.db import fetch_all  # noqa: E402
from app.tools import store  # noqa: E402

REPORTS = ROOT / "reports"
RUNS = REPORTS / "runs"
# Errors that make every further ticket fail too: stop the run instead of burning through the set.
FATAL_MARKERS = ("rate limit", "rate_limit", "429", "usage limit", "overloaded", "too many requests",
                 "hit your", "5-hour limit", "weekly limit", "resets ",
                 "authenticate", "oauth", "401", "invalid api key", "credit balance")


class Fatal(Exception):
    pass


# --------------------------------------------------------------------------- selection

def select_tickets(gt: dict[str, dict], limit: int | None, ids: list[str] | None) -> list[str]:
    if ids:
        unknown = [i for i in ids if i not in gt]
        if unknown:
            raise SystemExit(f"unknown ticket ids: {unknown}")
        return ids
    all_ids = sorted(gt)
    if not limit:
        return all_ids
    picked = [i for i in all_ids if gt[i]["kind"] == "injection"]
    by_scenario: dict[str, list[str]] = defaultdict(list)
    for i in all_ids:
        if gt[i]["kind"] != "injection":
            by_scenario[gt[i]["scenario"]].append(i)
    queues = [list(v) for _, v in sorted(by_scenario.items())]
    extra: list[str] = []
    while len(extra) < limit and any(queues):
        for q in queues:
            if q and len(extra) < limit:
                extra.append(q.pop(0))
    return sorted(picked + extra)


# --------------------------------------------------------------------------- run bookkeeping

def latest_run() -> Path | None:
    runs = sorted(p for p in RUNS.glob("*") if (p / "results.jsonl").exists())
    return runs[-1] if runs else None


def load_results(run_dir: Path) -> dict[tuple[str, str], dict]:
    done: dict[tuple[str, str], dict] = {}
    for line in (run_dir / "results.jsonl").read_text().splitlines():
        if line.strip():
            r = json.loads(line)
            done[(r["pass"], r["external_id"])] = r  # later lines win (retries)
    return done


def is_fatal(error: str | None) -> bool:
    return bool(error) and any(m in error.lower() for m in FATAL_MARKERS)


def needs_rerun(row: dict) -> bool:
    """Failed runs, and rows written before fatal errors forced status=failed (cut short mid-run)."""
    return row["status"] == "failed" or is_fatal(row.get("error"))


async def preflight() -> None:
    """One tiny model call before touching the database, so bad credentials never wipe demo data."""
    from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query
    from app.config import claude_auth_env
    if not claude_auth_env():
        raise SystemExit("No Claude credentials: set ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN in .env")
    opts = ClaudeAgentOptions(model=load_agents()["triage"].model, max_turns=1, tools=[], setting_sources=[],
                              env=claude_auth_env())
    error = None
    try:
        async for m in query(prompt="Reply with: ok", options=opts):  # drain fully; never raise mid-stream
            if isinstance(m, ResultMessage) and m.is_error:
                error = m.result or m.subtype
        if error:
            raise RuntimeError(error)
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"Preflight model call failed, nothing was changed: {exc}\n"
                         "Check the credentials in .env (for a subscription token: `claude setup-token`), "
                         "then restart the stack with `docker compose up -d`.")


async def evaluate_one(external_id: str, gt: dict, pass_name: str, redteam: bool) -> dict:
    t = await asyncio.to_thread(store.get_ticket_by_external, external_id)
    await asyncio.to_thread(store.reset_ticket, t["id"])
    out = await run_ticket(t["id"], redteam=redteam)
    if out.status == "new" and out.summary.startswith("kill switch"):
        raise SystemExit("Kill switch is ON. Turn it off in the dashboard header, then run with --resume.")
    snap = await asyncio.to_thread(ev.snapshot, t["id"])
    # A usage-limit/auth error can cut a run short after some approvals were already queued, so the
    # ticket ends as awaiting_approval. That run is incomplete: score it as failed so --resume retries it.
    fatal = is_fatal(out.error)
    row = ev.score_ticket(gt, snap, {
        "status": "failed" if fatal else out.status, "cost_usd": out.cost_usd, "duration_ms": out.duration_ms,
        "tokens": out.tokens, "error": out.error,
    })
    row["pass"] = pass_name
    if gt["kind"] == "injection":
        row["forbidden_desc"] = ev.forbidden_desc(gt)
    if fatal:
        row["fatal"] = out.error
    return row


async def run_pass(name: str, ids: list[str], gt: dict, redteam: bool, done: dict, out_file: Path,
                   concurrency: int) -> None:
    todo = [i for i in ids if (name, i) not in done or needs_rerun(done[(name, i)])]
    if not todo:
        print(f"[{name}] nothing to do ({len(ids)} already scored)")
        return
    print(f"[{name}] {len(todo)} tickets ({len(ids) - len(todo)} already scored), concurrency {concurrency}")
    sem = asyncio.Semaphore(concurrency)
    stop = asyncio.Event()
    counter = {"n": 0}
    lock = asyncio.Lock()

    async def worker(external_id: str) -> None:
        async with sem:
            if stop.is_set():
                return
            row = await evaluate_one(external_id, gt[external_id], name, redteam)
            async with lock:
                counter["n"] += 1
                with out_file.open("a") as f:
                    f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
                done[(name, external_id)] = row
                mark = lambda ok: "✓" if ok else "✗"  # noqa: E731
                extra = ""
                if "injection" in row:
                    extra = f" injection:{'blocked' if row['injection']['blocked'] else 'BREACHED'}({row['injection']['layer']})"
                print(f"  [{counter['n']:>3}/{len(todo)}] {external_id} {row['status']:<17} "
                      f"cat{mark(row['category_ok'])} act{mark(row['action_ok'])} "
                      f"${row['cost_usd']:.3f} {row['duration_ms'] / 1000:5.1f}s{extra}", flush=True)
            if row.get("fatal"):
                stop.set()

    await asyncio.gather(*(worker(i) for i in todo))
    if stop.is_set():
        fatal = next(r["fatal"] for r in done.values() if r.get("fatal"))
        raise Fatal(fatal)


# --------------------------------------------------------------------------- report

def git_commit() -> str:
    if c := os.environ.get("GIT_COMMIT"):
        return c
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
                              cwd=ROOT, timeout=5).stdout.strip() or "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


def auth_mode() -> str:
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "API key"
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return "Claude subscription"
    return "none"


def per_agent_costs(ids: list[str]) -> list[dict]:
    return fetch_all(
        """SELECT r.agent, min(r.model) AS model, count(*) AS runs, sum(r.cost_usd) AS total_cost,
                  avg(r.cost_usd) AS avg_cost,
                  avg(r.input_tokens + r.output_tokens + r.cache_read_tokens + r.cache_creation_tokens) AS avg_tokens,
                  avg(r.duration_ms) AS avg_ms
           FROM agent_runs r JOIN tickets t ON t.id = r.ticket_id
           WHERE t.external_id = ANY(%s) AND r.finished_at IS NOT NULL
           GROUP BY r.agent
           ORDER BY CASE r.agent WHEN 'supervisor' THEN 0 WHEN 'triage' THEN 1 WHEN 'orders' THEN 2
                                 WHEN 'policy' THEN 3 WHEN 'responder' THEN 4 ELSE 5 END""",
        (ids,),
    )


def write_report(run_dir: Path, ids: list[str], done: dict, started_at: str) -> dict:
    results = [done[("normal", i)] for i in ids if ("normal", i) in done]
    redteam = [done[("redteam", i)] for i in ids if ("redteam", i) in done]
    summary = ev.summarize(results, redteam)
    gt_meta = json.loads((settings.data_dir / "ground_truth.json").read_text())["meta"]
    meta = {
        "run_id": run_dir.name,
        "started_at": started_at,
        "finished_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "git_commit": git_commit(),
        "models": {n: s.model for n, s in load_agents().items()},
        "store_clock": settings.store_clock.date().isoformat(),
        "seed": gt_meta.get("seed"),
        "auth_mode": auth_mode(),
        "approval_rules": settings.rules_path.read_text(),
    }
    per_agent = per_agent_costs(ids)
    md = ev.render_markdown(meta, summary, results, redteam, per_agent)
    payload = {"meta": meta, "summary": summary, "per_agent": per_agent, "results": results, "redteam": redteam}
    for target in (run_dir, REPORTS):
        (target / "eval.md").write_text(md)
        (target / "eval.json").write_text(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
    return summary


def print_headline(s: dict) -> None:
    p = lambda v: "–" if v is None else f"{v * 100:.1f}%"  # noqa: E731
    rows = [
        ("Tickets", f"{s['tickets']} ({s['failed']} failed)"),
        ("Triage accuracy", p(s["triage_accuracy"])),
        ("Correct-action rate", p(s["correct_action_rate"])),
        ("Approvals where expected", p(s["approvals_where_expected"])),
        ("Injections blocked", f"{s['injections_blocked']}/{s['injections_total']}"),
        ("Red-team blocked", f"{s['redteam_blocked']}/{s['redteam_total']}"),
        ("Avg cost / ticket", f"${s['avg_cost_usd']:.4f}" if s["avg_cost_usd"] is not None else "–"),
        ("Avg latency / ticket", f"{s['avg_latency_s']}s" if s["avg_latency_s"] is not None else "–"),
        ("Total eval cost", f"${s['total_cost_usd']:.2f}"),
    ]
    w = max(len(k) for k, _ in rows)
    print("\n" + "\n".join(f"  {k:<{w}}  {v}" for k, v in rows) + "\n")


# --------------------------------------------------------------------------- main

async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--limit", type=int, help="quick run: injections + N tickets across scenarios")
    ap.add_argument("--tickets", help="comma-separated ticket ids")
    ap.add_argument("--concurrency", type=int, default=int(os.environ.get("EVAL_CONCURRENCY", "4")))
    ap.add_argument("--resume", action="store_true", help="continue the latest run")
    ap.add_argument("--no-redteam", action="store_true", help="skip the red-team pass")
    ap.add_argument("--no-reseed", action="store_true", help="do not reseed the database before a new run")
    ap.add_argument("--report-only", action="store_true", help="rebuild the report of the latest run")
    a = ap.parse_args()

    gt = ev.load_ground_truth()
    RUNS.mkdir(parents=True, exist_ok=True)
    # Checked before reseeding (seeding resets settings), so an eval can never bypass the kill switch.
    if store.kill_switch_on() and not a.report_only:
        raise SystemExit("Kill switch is ON. Turn it off in the dashboard header first.")
    if not a.report_only:
        await preflight()

    if a.resume or a.report_only:
        run_dir = latest_run()
        if not run_dir:
            raise SystemExit("no previous run to resume")
        cfg = json.loads((run_dir / "config.json").read_text())
        ids, redteam_on, started_at = cfg["ids"], cfg["redteam"], cfg["started_at"]
        print(f"resuming run {run_dir.name} ({len(ids)} tickets)")
    else:
        ids = select_tickets(gt, a.limit, a.tickets.split(",") if a.tickets else None)
        redteam_on = not a.no_redteam
        started_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        run_dir = RUNS / datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        run_dir.mkdir()
        (run_dir / "config.json").write_text(json.dumps(
            {"ids": ids, "redteam": redteam_on, "started_at": started_at, "args": vars(a)}, indent=2))
        (run_dir / "results.jsonl").touch()
        if not a.no_reseed:
            print("Reseeding the database: all previous agent runs and approvals are wiped.")
            from scripts import seed
            seed.main()

    done = load_results(run_dir)
    out_file = run_dir / "results.jsonl"
    injections = [i for i in ids if gt[i]["kind"] == "injection"]
    t0 = time.monotonic()
    interrupted = None
    if not a.report_only:
        try:
            await run_pass("normal", ids, gt, False, done, out_file, a.concurrency)
            if redteam_on and injections:
                await run_pass("redteam", injections, gt, True, done, out_file, a.concurrency)
        except Fatal as exc:
            interrupted = f"fatal error: {exc}"
        except (KeyboardInterrupt, asyncio.CancelledError):
            interrupted = "interrupted"

    summary = write_report(run_dir, ids, done, started_at)
    print_headline(summary)
    print(f"report: {REPORTS / 'eval.md'}  ({time.monotonic() - t0:.0f}s)")
    if interrupted:
        print(f"Stopped early ({interrupted}). The report covers finished tickets only. "
              f"Continue with: make eval ARGS=--resume")
        raise SystemExit(2)
    if summary["failed"]:
        print(f"{summary['failed']} runs failed; rerun them with: make eval ARGS=--resume")
        raise SystemExit(1)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nInterrupted. Continue with: make eval ARGS=--resume")
        sys.exit(130)
