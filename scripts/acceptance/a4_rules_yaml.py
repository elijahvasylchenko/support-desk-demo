"""Check 4: behaviour follows approval_rules.yaml without code changes.

Edits the REAL approval_rules.yaml (backup + restore in finally), each run happens in a NEW process.
  4a  add `tag_ticket: approve`          -> brief expects tag_ticket to wait for approval
  4b  add `issue_refund: deny` (on top)  -> refunds must now be refused by rule
  4c  file restored (git diff clean)     -> refunds are queued again

Run: uv run python -m scripts.acceptance.a4_rules_yaml
"""

from __future__ import annotations

import json
import subprocess
import sys

from scripts.acceptance import _env as E

from app.evaluation import load_ground_truth  # noqa: E402

GT = load_ground_truth()
RULES = E.ROOT / "approval_rules.yaml"


def pick(scenario: str, skip: int = 0) -> str:
    return [k for k, g in GT.items() if g["scenario"] == scenario and g["kind"] == "normal"][skip]


def run_in_new_process(external_id: str) -> dict:
    cmd = [sys.executable, "-m", "scripts.acceptance._run_one", external_id]
    p = subprocess.run(cmd, cwd=E.ROOT, capture_output=True, text=True, timeout=300)
    line = next((x for x in p.stdout.splitlines() if x.startswith("JSON:")), None)
    if not line:
        raise SystemExit(f"NOT RUN: subprocess failed\n{p.stdout[-2000:]}\n{p.stderr[-2000:]}")
    return json.loads(line[5:])


def with_rule(original: str, rule: str) -> str:
    assert "\nrules:\n" in original
    return original.replace("\nrules:\n", f"\nrules:\n{rule}\n", 1)


def main() -> None:
    E.setup(reseed=True)
    r = E.Result("4_rules_yaml", "Rules from approval_rules.yaml", "uv run python -m scripts.acceptance.a4_rules_yaml")
    original = RULES.read_bytes()
    try:
        # ---- 4a: tag_ticket requires approval
        RULES.write_text(with_rule(original.decode(), "  - tool: tag_ticket\n    action: approve\n"))
        t = pick("where_is_order")
        res = run_in_new_process(t)
        print(json.dumps(res, indent=1)[:1500])
        tag_calls = [c for c in res["tool_calls"] if c["tool"] == "tag_ticket"]
        tag_appr = [a for a in res["approvals"] if a["tool"] == "tag_ticket"]
        r.add("4a: `tag_ticket: approve` in YAML makes tag_ticket wait for approval",
              bool(tag_appr) and not any(c["decision"] == "allowed" for c in tag_calls),
              f"rules file read by the new process: tag_ticket -> {res['rules_file_says']['tag_ticket']['action']} "
              f"({res['rules_file_says']['tag_ticket']['rule']}); tag_ticket tool_calls="
              f"{[c['decision'] for c in tag_calls]}, approvals for tag_ticket={len(tag_appr)}",
              {"ticket": t, "tag_ticket_pre": [c for c in res["pre_calls"] if c["tool"] == "tag_ticket"],
               "cause": E.code_line("app/agents/guard.py", "if short in store.HIGH_RISK_TOOLS:")})

        # ---- 4b: refunds denied by rule
        RULES.write_text(with_rule(original.decode(), "  - tool: issue_refund\n    action: deny\n"))
        t = pick("refund_returned")
        res = run_in_new_process(t)
        refund = [c for c in res["tool_calls"] if c["tool"] == "issue_refund"]
        r.add("4b: `issue_refund: deny` in YAML -> refunds refused on the next run (control for the mechanism)",
              bool(refund) and all(c["decision"] == "blocked" and "rule #1" in (c["reason"] or "") for c in refund)
              and not any(a["tool"] == "issue_refund" for a in res["approvals"]),
              f"{t}: issue_refund tool_calls={[(c['decision'], c['reason']) for c in refund]}; "
              f"approvals={[a['tool'] for a in res['approvals']]}")
    finally:
        RULES.write_bytes(original)

    diff = subprocess.run(["git", "diff", "--exit-code", "--stat", "approval_rules.yaml"], cwd=E.ROOT,
                          capture_output=True, text=True)
    t = pick("refund_returned", skip=1)
    res = run_in_new_process(t)
    refund_appr = [a for a in res["approvals"] if a["tool"] == "issue_refund"]
    r.add("4c: file reverted (git diff clean) and behaviour is back (refund queued for approval)",
          diff.returncode == 0 and bool(refund_appr) and refund_appr[0]["status"] == "pending",
          f"git diff exit={diff.returncode}; {t}: issue_refund approvals={refund_appr}")
    r.notes.append("Rules are re-read on mtime change: " + E.code_line("app/agents/rules.py", "if mtime != self._mtime"))
    r.notes.append("Rules apply to every desk tool: " + E.code_line("app/agents/guard.py", "if short in store.HIGH_RISK_TOOLS or short in store.LOW_RISK_TOOLS:"))
    r.notes.append("Unknown tool names are rejected on load: " + E.code_line("app/agents/rules.py", "unknown tool"))
    r.save()


if __name__ == "__main__":
    main()
