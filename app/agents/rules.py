"""approval_rules.yaml: decide auto / approve / deny for a risky tool call. Re-read when the file changes."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from app.config import settings

ACTIONS = ("auto", "approve", "deny")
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
                if r.get("action") not in ACTIONS:
                    raise ValueError(f"approval rule #{i + 1}: action must be one of {ACTIONS}")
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
