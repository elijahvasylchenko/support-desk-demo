"""Per-agent tokens and cost, reconciled to the SDK's exact per-model numbers.

What the SDK gives us:
  * ResultMessage.model_usage[model]: exact tokens + costUSD per model for the whole agent tree.
  * AssistantMessage.usage per API call, grouped by parent_tool_use_id (= which subagent).
    Input/cache counts are real; per-step output_tokens is a streaming placeholder.

So for every model we scale each agent's observed token counts so that, per token type, they add up
to the model's exact totals, then split the model's exact costUSD by price-weighted tokens.
Totals per model and per ticket are exact; only the split between agents that share a model is derived.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Relative price weights vs. one uncached input token (Anthropic pricing structure).
W_INPUT, W_OUTPUT, W_CACHE_WRITE, W_CACHE_READ = 1.0, 5.0, 1.25, 0.1
FIELDS = ("input", "output", "cache_read", "cache_creation")
MU_KEYS = {"input": "inputTokens", "output": "outputTokens",
           "cache_read": "cacheReadInputTokens", "cache_creation": "cacheCreationInputTokens"}


@dataclass
class TokenTally:
    input: float = 0
    output: float = 0
    cache_read: float = 0
    cache_creation: float = 0
    seen: set[str] = field(default_factory=set)

    def add(self, usage: dict[str, Any] | None, message_id: str | None) -> int:
        """Add one API response's usage (deduplicated by message id). Returns tokens added."""
        if not usage or (message_id and message_id in self.seen):
            return 0
        if message_id:
            self.seen.add(message_id)
        vals = {
            "input": int(usage.get("input_tokens") or 0),
            "output": int(usage.get("output_tokens") or 0),
            "cache_read": int(usage.get("cache_read_input_tokens") or 0),
            "cache_creation": int(usage.get("cache_creation_input_tokens") or 0),
        }
        for k, v in vals.items():
            setattr(self, k, getattr(self, k) + v)
        return sum(vals.values())

    @property
    def weight(self) -> float:
        return (self.input * W_INPUT + self.output * W_OUTPUT
                + self.cache_creation * W_CACHE_WRITE + self.cache_read * W_CACHE_READ)

    @property
    def total(self) -> int:
        return int(round(self.input + self.output + self.cache_read + self.cache_creation))


def _same_model(a: str, b: str) -> bool:
    return a == b or a.startswith(b) or b.startswith(a)


def reconcile(
    tallies: dict[str, tuple[str, TokenTally]],
    model_usage: dict[str, dict[str, Any]] | None,
    total_cost_usd: float | None,
) -> dict[str, tuple[TokenTally, float]]:
    """tallies: run_key -> (model, observed tally). Returns run_key -> (reconciled tally, cost_usd)."""
    out = {k: (TokenTally(**{f: getattr(t, f) for f in FIELDS}), 0.0) for k, (_, t) in tallies.items()}
    if not tallies:
        return out
    costs = {k: 0.0 for k in tallies}

    for model_key, mu in (model_usage or {}).items():
        runs = [k for k, (m, _) in tallies.items() if _same_model(m, model_key)]
        if not runs:
            continue
        # scale each token type to the model's exact total
        for f in FIELDS:
            exact = float(mu.get(MU_KEYS[f]) or 0)
            observed = sum(getattr(out[k][0], f) for k in runs)
            for k in runs:
                share = getattr(out[k][0], f) / observed if observed else 1 / len(runs)
                setattr(out[k][0], f, exact * share)
        weight = sum(out[k][0].weight for k in runs) or 1.0
        for k in runs:
            costs[k] += float(mu.get("costUSD") or 0) * out[k][0].weight / weight

    # any cost on a model no agent claimed (should not happen) is spread by weight so totals match
    target = float(total_cost_usd) if total_cost_usd is not None else sum(costs.values())
    rest = target - sum(costs.values())
    if abs(rest) > 1e-9:
        total_w = sum(t.weight for t, _ in out.values()) or 1.0
        for k in costs:
            costs[k] += rest * out[k][0].weight / total_w
    return {k: (out[k][0], costs[k]) for k in out}
