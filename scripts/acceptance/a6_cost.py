"""Check 6: tokens and USD in the logs come from the SDK's usage/cost data, not hand-calculated.

One live run with dump=JSONL of every SDK message, then reconcile the DB against the SDK:
  * sum(agent_runs.cost_usd) == last ResultMessage.total_cost_usd
  * decisions(kind=outcome).cost_usd == same
  * per model: summed agent_runs tokens == ResultMessage.model_usage[model] tokens, cost == costUSD
  * grep: no USD price table in the code (only relative weights used to split a model's cost between agents)

Run: uv run python -m scripts.acceptance.a6_cost
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from collections import defaultdict

from scripts.acceptance import _env as E

from app.agents.costs import _same_model  # noqa: E402
from app.evaluation import load_ground_truth  # noqa: E402

GT = load_ground_truth()
TOK = {"input_tokens": "inputTokens", "output_tokens": "outputTokens",
       "cache_read_tokens": "cacheReadInputTokens", "cache_creation_tokens": "cacheCreationInputTokens"}


async def main() -> None:
    E.setup(reseed=True)
    r = E.Result("6_cost", "Cost and usage from the SDK", "uv run python -m scripts.acceptance.a6_cost")
    ext = next(k for k, g in GT.items() if g["scenario"] == "damaged_recent" and g["kind"] == "normal")
    t = E.ticket(ext)
    E.OUT_DIR.mkdir(parents=True, exist_ok=True)
    dump = E.OUT_DIR / "6_cost_dump.jsonl"
    out = await E.run(t["id"], dump=dump)
    msgs = [json.loads(x) for x in dump.read_text().splitlines()]
    results = [m for m in msgs if m["type"] == "ResultMessage"]
    last = results[-1]
    sdk_total = float(last["total_cost_usd"])
    mu = last["model_usage"] or {}
    snap = E.snapshot(t["id"])
    runs = snap["agent_runs"]
    db_total = sum(float(a["cost_usd"]) for a in runs)
    outcome = next(d["detail"] for d in snap["decisions"] if d["kind"] == "outcome")
    print(f"  {ext}: {len(results)} ResultMessage(s), total_cost_usd per segment="
          f"{[round(float(m['total_cost_usd']), 6) for m in results]}")

    r.add("ticket cost in DB == SDK ResultMessage.total_cost_usd",
          abs(db_total - sdk_total) < 1e-5 and abs(outcome["cost_usd"] - sdk_total) < 1e-5
          and abs(out.cost_usd - sdk_total) < 1e-9,
          f"SDK total_cost_usd={sdk_total:.6f}; sum(agent_runs.cost_usd)={db_total:.6f}; "
          f"decisions.outcome.cost_usd={outcome['cost_usd']}; RunOutcome.cost_usd={out.cost_usd:.6f}")

    per_model: dict[str, dict] = {}
    for model, u in mu.items():
        rows = [a for a in runs if _same_model(a["model"], model)]
        db = {k: sum(int(a[k]) for a in rows) for k in TOK}
        sdk = {k: int(u.get(v) or 0) for k, v in TOK.items()}
        per_model[model] = {"agents": sorted({a["agent"] for a in rows}), "db_tokens": db, "sdk_tokens": sdk,
                            "db_cost": round(sum(float(a["cost_usd"]) for a in rows), 6),
                            "sdk_costUSD": round(float(u.get("costUSD") or 0), 6)}
    tok_ok = all(all(abs(v["db_tokens"][k] - v["sdk_tokens"][k]) <= len(v["agents"]) for k in TOK)
                 for v in per_model.values())  # rounding of the per-agent split: at most 1 token per agent
    cost_ok = all(abs(v["db_cost"] - v["sdk_costUSD"]) < 1e-5 for v in per_model.values())
    r.add("per-model tokens and cost in DB == SDK ResultMessage.model_usage", tok_ok and cost_ok,
          f"{len(per_model)} model(s) reconciled; tokens match={tok_ok}; cost match={cost_ok}", per_model)

    # where per-agent numbers come from
    by_parent = defaultdict(int)
    for m in msgs:
        if m["type"] == "AssistantMessage" and m.get("usage"):
            by_parent[m.get("parent_tool_use_id") or "supervisor"] += 1
    shared = {m: v["agents"] for m, v in per_model.items() if len(v["agents"]) > 1}
    r.add("per-agent split", "PARTIAL" if shared else "PASS",
          f"each agent's raw token counts come from SDK AssistantMessage.usage ({sum(by_parent.values())} messages); "
          f"agents that share a model ({shared}) get the model's exact SDK cost split by price-weighted tokens "
          "(relative weights, not prices) - per-model and per-ticket totals are exact, the split between "
          "agents of one model is derived",
          {"code": [E.code_line("app/agents/costs.py", "W_INPUT, W_OUTPUT, W_CACHE_WRITE, W_CACHE_READ"),
                    E.code_line("app/agents/costs.py", 'costs[k] += float(mu.get("costUSD") or 0)'),
                    E.code_line("app/agents/runner.py", "total_cost = float(result.total_cost_usd or 0)")]})

    # no hand-written $ prices anywhere
    grep = subprocess.run(["grep", "-rnEi", r"per[_ ]?million|price_per|usd_per|\$/m|1_000_000|1e6|pricing\s*=",
                           "app", "scripts", "--include=*.py"], cwd=E.ROOT, capture_output=True, text=True)
    hits = [h for h in grep.stdout.splitlines() if "scripts/acceptance" not in h]
    weights = re.findall(r"W_\w+", (E.ROOT / "app/agents/costs.py").read_text())
    r.add("no USD price table in the code", not hits,
          f"grep for price constants -> {len(hits)} hit(s); only relative weights {sorted(set(weights))}", hits or None)
    r.notes.append("Metrics page and eval read agent_runs.cost_usd / RunOutcome.cost_usd: "
                   + subprocess.run(["grep", "-n", "cost_usd", "app/web/queries.py"], cwd=E.ROOT,
                                    capture_output=True, text=True).stdout.strip().replace("\n", " | ")[:600])
    r.save()


if __name__ == "__main__":
    asyncio.run(main())
