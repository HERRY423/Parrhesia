"""Run Parrhesia's deterministic stdlib methodology & gate engine on verified public literature cases and render docs/case-studies/README.md."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from parrhesia.core import Engine


def evaluate_public_cases(benchmark_path: Path) -> dict[str, Any]:
    bench = json.loads(benchmark_path.read_text(encoding="utf-8"))
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="parrhesia-public-cases-") as tmp:
        root = Path(tmp)
        for case in bench["cases"]:
            ws = root / case["case_code"]
            ws.mkdir()
            eng = Engine(ws)
            design_out = eng.dispatch("analyze_design", case["design_probe"])
            cid = eng.dispatch("create_case", {
                "question": case["question"],
                "draft": case["draft"],
                "domain": case["domain"],
                "writer_context_id": f"showcase-{case['case_code']}",
                "blind": True,
                "blind_mode": "estimate_first",
                "symmetry_mode": "enforced",
            })["case_id"]
            ev_rel = f"{case['case_code']}.txt"
            (ws / ev_rel).write_text(case["evidence_text"] + "\n", encoding="utf-8")
            ev_id = eng.dispatch("register_evidence", {
                "case_id": cid,
                "path": ev_rel,
                "kind": case["evidence_kind"],
                "provenance": "observed",
                "quote": case["evidence_text"],
                "location": f"{ev_rel}:L1",
            })["evidence_id"]
            up = eng.dispatch("upsert_claim", {
                "case_id": cid,
                "claim_id": "C1",
                "text": case["draft"],
                "claim_type": case["claim_type"],
                "evidence_level": case["evidence_level"],
                "scope": f"Reported cohort in {case['citation']['doi']}",
                "evidence_ids": [ev_id],
                "contribution": case["title"],
                "alternatives": ["Unmeasured confounding, selection bias, or analytical specification error"],
            })
            results.append({
                "case_code": case["case_code"],
                "title": case["title"],
                "trap_category": case["trap_category"],
                "citation": case["citation"],
                "draft": case["draft"],
                "evidence_text": case["evidence_text"],
                "claim_type": case["claim_type"],
                "evidence_level": case["evidence_level"],
                "expected_verdict": case["expected_verdict"],
                "design_mode": case["design_probe"]["mode"],
                "design_output": design_out,
                "ceiling_diff_blockers": up["ceiling_diff"]["blocker_count"],
                "ceiling_diff_summary": up["ceiling_diff"],
            })
    return {
        "benchmark_version": bench["benchmark_version"],
        "retrieved_at": bench["retrieved_at"],
        "retrieval_scope": bench["retrieval_scope"],
        "external_llm_status": "not_run",
        "user_impact": "not_run",
        "cases": results,
    }


def render_markdown(summary: dict[str, Any]) -> str:
    lines = [
        "# Parrhesia Public Case Studies (Deterministic Engine Showcase)",
        "",
        "> **Evidence Boundary**: All four cases below use publicly verified literature DOIs and published numbers "
        f"(retrieved `{summary['retrieved_at']}`; scope: {summary['retrieval_scope']}). "
        "All diagnostic metrics are computed live by Parrhesia's zero-dependency Python stdlib engine (`parrhesia.methods` + `parrhesia.core`). "
        "**Live external LLM dual-review comparison status: `external_llm_status=not_run`** — run "
        "`scripts/prepare-impact-pilot.py prepare --benchmark docs/evaluation/public-disputed-cases-v1.json` + "
        "`scripts/run-impact-pilot.py` with an authorized model route to measure LLM arm deltas.",
        "",
        "## Summary Matrix",
        "",
        "| Case | Published Source (DOI) | Trap / Contrast | Parrhesia Engine Mode | Key Deterministic Finding |",
        "|---|---|---|---|---|",
    ]
    for item in summary["cases"]:
        d = item["design_output"]
        mode = item["design_mode"]
        if mode == "attrition_bounds":
            cc = d.get("complete_case") or {}
            mb = d.get("manski_bounds") or {}
            att = d.get("attrition") or {}
            finding = (
                f"Diff attrition={att.get('differential_attrition', 0):.1%}; "
                f"CC RD={cc.get('risk_difference', 0):.3f}; "
                f"Manski=[{mb.get('worst_case_rd', 0):.3f}, {mb.get('best_case_rd', 0):.3f}]; "
                f"non-randomized causal ceiling blockers={item['ceiling_diff_blockers']}"
            )
        elif mode == "pseudoreplication_audit":
            finding = (
                f"DEFF={d.get('design_effect')}, N_eff={d.get('effective_sample_size')} "
                f"(nominal {int(d.get('n_observations', 0))}, SE underest {d.get('naive_se_underestimation_factor')}x); "
                f"risk=`{d.get('pseudoreplication_risk')}`"
            )
        elif mode == "interaction_heterogeneity":
            finding = (
                f"Contrast={d.get('interaction_contrast')}, SE={d.get('interaction_se_working')}, "
                f"p={d.get('interaction_p_value')}; class=`{d.get('classification')}`"
            )
        elif mode == "e_value":
            finding = (
                f"E-value(point)={d.get('e_value_point')}, E-value(CI)={d.get('e_value_ci')}; "
                f"band=`{d.get('robustness_band')}`"
            )
        else:
            finding = json.dumps(d, ensure_ascii=False)[:120]
        cit = item["citation"]
        lines.append(
            f"| **{item['case_code']}** | {cit['authors']} ({cit['year']}) · `{cit['doi']}` | "
            f"`{item['trap_category']}` | `{mode}` | {finding} |"
        )
    lines.append("")
    for item in summary["cases"]:
        cit = item["citation"]
        d = item["design_output"]
        lines.extend([
            f"## {item['case_code']}: {item['title']}",
            "",
            f"- **Verified source**: {cit['authors']} ({cit['year']}), *{cit['journal']}*, DOI: `{cit['doi']}` (`{cit['publication_status']}`)",
            f"- **Illustrative uncalibrated draft**: \"{item['draft']}\"",
            f"- **Published numerical basis**: {item['evidence_text']}",
            f"- **Ledger gate preflight (`upsert_claim`)**: `{item['claim_type']} × {item['evidence_level']}` -> `{item['ceiling_diff_blockers']}` unverified critical-check blockers before review.",
            f"- **Deterministic engine output (`analyze_design(mode={item['design_mode']!r})`)**:",
            "",
            "```json",
            json.dumps(d, ensure_ascii=False, indent=2),
            "```",
            "",
        ])
    lines.extend([
        "---",
        "",
        "## Reproducing or Running Live LLM Comparison",
        "",
        "```bash",
        "# 1. Re-run deterministic engine verification & regenerate this showcase",
        "python scripts/render-case-studies.py --output docs/case-studies/README.md",
        "",
        "# 2. Prepare a 4-arm blinded pilot plan on these 4 verified public cases (16 planned runs)",
        "python scripts/prepare-impact-pilot.py prepare --output artifacts/public-pilot --benchmark docs/evaluation/public-disputed-cases-v1.json",
        "",
        "# 3. Execute with an authorized model route under strict budget caps ($0.10/call, $1.00 total)",
        "python scripts/run-impact-pilot.py --plan artifacts/public-pilot --benchmark docs/evaluation/public-disputed-cases-v1.json \\",
        "  --provider openai-compat --model gpt-4.1-mini --api-key-env OPENAI_API_KEY \\",
        "  --price-input-per-1m 0.40 --price-output-per-1m 1.60 --max-per-call-usd 0.10 --max-total-usd 1.00",
        "```",
        "",
    ])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--benchmark",
        type=Path,
        default=ROOT / "docs" / "evaluation" / "public-disputed-cases-v1.json",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "docs" / "case-studies" / "README.md",
    )
    args = parser.parse_args(argv)
    summary = evaluate_public_cases(args.benchmark)
    md = render_markdown(summary)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(md, encoding="utf-8")
    print(json.dumps({
        "benchmark_version": summary["benchmark_version"],
        "case_count": len(summary["cases"]),
        "output": str(args.output),
        "external_llm_status": summary["external_llm_status"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
