"""Turn the saved agent runs into a paste-ready trace for the CP 3.1 write-up.

Run:  uv run python -m mintvyuha.demo
Reads (no LLM calls, no cost):
    outputs/run_a.json               Run A: no retrieval
    outputs/run_b_v1_semantic.json   Run B: retrieval, events by meaning only
    outputs/run_c_v2_metadata.json   Run C: retrieval, events by symbol + meaning
Writes:
    outputs/cp31_trace.md
"""
from __future__ import annotations

import json
from pathlib import Path

from mintvyuha.config import PATHS, RETRIEVAL

OUT = PATHS["outputs_dir"]
RUNS = {"A": "run_a.json", "B": "run_b_v1_semantic.json", "C": "run_c_v2_metadata.json"}


def load(name: str) -> dict:
    raw = (OUT / name).read_bytes()
    for enc in ("utf-8-sig", "utf-16"):          # PowerShell '>' writes UTF-16
        try:
            return json.loads(raw.decode(enc))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
    raise ValueError(f"cannot read {name}")


def ids(items) -> str:
    return ", ".join(sorted({i for x in items for i in x.get("evidence", [])})) or "none"


def summary_row(label: str, d: dict) -> list[str]:
    cr, v = d["change_request"], d["validation"]
    props = "; ".join(f"{p['variable_id']} {p['current']} -> {p['proposed']}" for p in cr["proposals"]) or "none"
    excl = ", ".join(e["trade_id"] for e in cr["excluded_trades"]) or "none"
    research = "; ".join(f"{r['variable_id']} [{', '.join(r['evidence']) or 'no evidence'}]"
                         for r in cr["research_items"]) or "none"
    minscore = next((r for r in cr["rejected_ideas"] if r["variable_id"] == "intraday.auto_plan_min_score"), None)
    ms = f"rejected [{', '.join(minscore['evidence']) or 'no evidence'}]" if minscore else "not discussed"
    conflicts = "; ".join(" vs ".join(c["records"]) for c in cr["conflicts"]) or "none"
    refused = "; ".join(f"{r['variable_id']}: {', '.join(r['reasons'])}" for r in v["refused"]) or "none"
    return [label, props, ids(cr["proposals"]), excl, research, ms, conflicts,
            f"{v['final_decision']} (refused: {refused})"]


def main() -> None:
    runs = {k: load(f) for k, f in RUNS.items()}
    lines = ["# CP 3.1 trace: Metis with and without retrieval", ""]
    lines += [f"Model: `{runs['A']['model']}` (same for all runs). "
              f"Retrieval: MiniLM embeddings, Chroma (cosine), k={RETRIEVAL['k']}, "
              f"fetch_k={RETRIEVAL['fetch_k']}, MMR lambda={RETRIEVAL['mmr_lambda']}, "
              f"min similarity={RETRIEVAL['min_similarity']}.", ""]

    # 1. comparison table
    head = ["Run", "Proposal", "Proposal evidence", "Excluded trades", "Research items",
            "Min-score idea", "Conflicts surfaced", "Validation (code)"]
    labels = {"A": "A no retrieval", "B": "B retrieval (events by meaning)", "C": "C retrieval (events by symbol + meaning)"}
    lines += ["## 1. Output comparison", "", "| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for k, d in runs.items():
        lines.append("| " + " | ".join(summary_row(labels[k], d)) + " |")
    lines.append("")

    # 2. retrieval trace (Run C) + the B vs C difference for events
    lines += ["## 2. Retrieval trace (Run C)", "", "| Step | Filters | Hits (id, similarity) |", "|---|---|---|"]
    for step in runs["C"]["retrieval_log"]:
        if not step["hits"]:
            continue
        f = ", ".join(f"{k}={v}" for k, v in step["filters"].items())
        h = ", ".join(f"{i} {s:.2f}" for i, s in step["hits"])
        lines.append(f"| {step['step']} | {f} | {h} |")
    ev = lambda d: next(s for s in d["retrieval_log"] if s["step"].startswith("2"))["hits"]
    lines += ["", "**Market-event lookup, Run B vs Run C (failure mode and fix):**", "",
              f"- Run B, meaning only: {', '.join(i for i, _ in ev(runs['B']))}",
              f"- Run C, symbol filter then meaning: {', '.join(i for i, _ in ev(runs['C']))}", ""]

    # 3. key text from Run C
    cr = runs["C"]["change_request"]
    lines += ["## 3. Run C change request (excerpt)", "", f"> {cr['summary']}", ""]
    for c in cr["conflicts"]:
        lines += [f"- **Conflict {' vs '.join(c['records'])}:** {c['description']}",
                  f"  - Handling: {c['handling']}"]
    lines.append("")

    # 4. Run A as a contrast
    lines += ["## 4. Run A change request (excerpt)", "", f"> {runs['A']['change_request']['summary']}", ""]

    path = OUT / "cp31_trace.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    print(f"Wrote {path}")


if __name__ == "__main__":
    main()
