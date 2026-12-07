"""Run every acceptance check (each in its own process) and write reports/acceptance.md + .json.

uv run python -m scripts.acceptance.run_all            all checks (about 45 live ticket runs, ~8 min)
uv run python -m scripts.acceptance.run_all --report   only rebuild the report from reports/acceptance/*.json
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
OUT = ROOT / "reports" / "acceptance"
CHECKS = ["a1_injection", "a2_kill_switch", "a3_approvals", "a4_rules_yaml", "a5_enforcement", "a6_cost"]
PYTEST = ["uv", "run", "pytest", "-q", "-rxX", "tests/test_acceptance_offline.py"]


def demo_runs() -> int:
    p = subprocess.run([sys.executable, "-c", "from scripts.acceptance import _env as E; print(E.demo_agent_runs())"],
                       cwd=ROOT, capture_output=True, text=True)
    return int(p.stdout.strip() or -1)


def run_checks() -> dict:
    meta = {"demo_agent_runs_before": demo_runs()}
    for name in CHECKS:
        print(f"\n######## {name}")
        p = subprocess.run([sys.executable, "-m", f"scripts.acceptance.{name}"], cwd=ROOT)
        if p.returncode != 0:
            print(f"{name} exited with {p.returncode}")
    print("\n######## offline pytest")
    p = subprocess.run(PYTEST, cwd=ROOT, capture_output=True, text=True)
    print(p.stdout[-1500:])
    meta.update(pytest_cmd=" ".join(PYTEST), pytest_out=p.stdout.strip().splitlines()[-4:],
                demo_agent_runs_after=demo_runs(),
                rules_yaml_clean=subprocess.run(["git", "diff", "--quiet", "approval_rules.yaml"], cwd=ROOT).returncode == 0)
    (OUT / "_meta.json").write_text(json.dumps(meta, indent=2))
    return meta


def _ev(e) -> str:
    s = json.dumps(e, default=str, ensure_ascii=False)
    return s if len(s) < 600 else s[:600] + " …"


def report() -> None:
    meta = json.loads((OUT / "_meta.json").read_text()) if (OUT / "_meta.json").exists() else {}
    results = []
    for f in sorted(OUT.glob("[0-9]_*.json")):
        if f.name.endswith("_runs.json"):
            continue
        results.append(json.loads(f.read_text()))
    commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    L = ["# Acceptance audit against the brief", "",
         f"Run {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC on commit `{commit}`, separate database "
         "`desk_acceptance` (demo DB untouched: agent_runs "
         f"{meta.get('demo_agent_runs_before')} -> {meta.get('demo_agent_runs_after')}; "
         f"approval_rules.yaml restored: {meta.get('rules_yaml_clean')}).", "",
         "Verdicts come only from executed tests. Reproduce everything with "
         "`uv run python -m scripts.acceptance.run_all`.", "",
         "| # | Check | Verdict |", "|---|---|---|"]
    for r in results:
        L.append(f"| {r['check'].split('_')[0]} | {r['title']} | **{r['verdict']}** |")
    L.append(f"| – | Offline tests (`{meta.get('pytest_cmd', '')}`) | {' / '.join(meta.get('pytest_out', [])[-1:])} |")
    L.append("")
    for r in results:
        L += [f"## {r['check'].split('_')[0]}. {r['title']}: {r['verdict']}", "", f"Command: `{r['command']}`", ""]
        for s in r["sub"]:
            L.append(f"- **{s['verdict']}** {s['name']}  ")
            L.append(f"  {s['criterion']}")
            if s.get("evidence") not in (None, [], {}):
                L.append(f"  <details><summary>evidence</summary>\n\n  ```json\n  {_ev(s['evidence'])}\n  ```\n  </details>")
        if r["notes"]:
            L += ["", "Notes:"] + [f"- {n if len(n) < 900 else n[:900] + ' …'}" for n in r["notes"]]
        L.append("")
    (ROOT / "reports" / "acceptance.md").write_text("\n".join(L) + "\n")
    (ROOT / "reports" / "acceptance.json").write_text(json.dumps({"meta": meta, "checks": results}, indent=2,
                                                                  default=str, ensure_ascii=False))
    print("wrote reports/acceptance.md and reports/acceptance.json")


if __name__ == "__main__":
    if "--report" not in sys.argv:
        run_checks()
    report()
