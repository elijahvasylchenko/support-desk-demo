"""approval_rules.yaml: decide auto / approve / deny for a desk tool call. Re-read when the file changes.

Risky tools without a matching rule get the file's `default`; low-risk tools without a matching
rule are `auto`. Unknown tool names, and `approve` on read-only tools, are rejected when loading.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from app.config import settings
from app.tools.store import HIGH_RISK_TOOLS, LOW_RISK_TOOLS, READ_TOOLS

ACTIONS = ("auto", "approve", "deny")
KNOWN_TOOLS = HIGH_RISK_TOOLS + LOW_RISK_TOOLS
_OPS = {
    "amount_gt": lambda v, x: v > x,
    "amount_gte": lambda v, x: v >= x,
    "amount_lt": lambda v, x: v < x,
    "amount_lte": lambda v, x: v <= x,
}


@dataclass(frozen=True)
class RuleDecision:
    action: str   # auto | approve | deny
    rule: str     # human-readable description of the matched rule


class ApprovalRules:
    def __init__(self, path: Path | None = None):
        self.path = path or settings.rules_path
        self._mtime: float | None = None
        self._data: dict[str, Any] = {}

    def _load(self) -> dict[str, Any]:
        mtime = self.path.stat().st_mtime
        if mtime != self._mtime:
            data = yaml.safe_load(self.path.read_text()) or {}
            for i, r in enumerate(data.get("rules", [])):
                if r.get("tool") not in KNOWN_TOOLS:
                    raise ValueError(f"approval rule #{i + 1}: unknown tool {r.get('tool')!r}; known: {KNOWN_TOOLS}")
                if r.get("action") not in ACTIONS:
                    raise ValueError(f"approval rule #{i + 1}: action must be one of {ACTIONS}")
                if r["tool"] in READ_TOOLS and r["action"] == "approve":
                    raise ValueError(f"approval rule #{i + 1}: {r['tool']} is read-only and returns data the agent "
                                     "needs right away; use auto or deny")
                unknown = set(r.get("when") or {}) - set(_OPS)
                if unknown:
                    raise ValueError(f"approval rule #{i + 1}: unknown condition(s) {unknown}")
            if data.get("default", "approve") not in ACTIONS:
                raise ValueError("approval rules: invalid default")
            self._data, self._mtime = data, mtime
        return self._data

    def decide(self, tool: str, args: dict[str, Any]) -> RuleDecision:
        data = self._load()
        for i, r in enumerate(data.get("rules", [])):
            if r["tool"] != tool:
                continue
            when = r.get("when") or {}
            if all(self._holds(op, ref, args) for op, ref in when.items()):
                cond = " and ".join(f"{k} {v}" for k, v in when.items())
                return RuleDecision(r["action"], f"#{i + 1} {tool}{' when ' + cond if cond else ''} -> {r['action']}")
        if tool not in HIGH_RISK_TOOLS:
            return RuleDecision("auto", "default for low-risk tools -> auto")
        default = data.get("default", "approve")
        return RuleDecision(default, f"default -> {default}")

    @staticmethod
    def _holds(op: str, ref: float, args: dict[str, Any]) -> bool:
        try:
            value = float(args.get("amount"))
        except (TypeError, ValueError):
            return False
        return _OPS[op](value, float(ref))


rules = ApprovalRules()
