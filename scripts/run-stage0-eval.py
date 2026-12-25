"""Run Stage 0 evaluation suite for Parrhesia (mechanical gates, ingestion, versioned inputs and prompt export)."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.eval_ingestion import run_ingestion_suite
from scripts.eval_inputs import input_fingerprint, policy_inputs
from scripts.eval_text_advisories import evaluate as run_text_advisory_suite
from scripts.stage0_eval import (
    COUNTERFACTUAL_PERTURBATIONS,
    EXPLORATORY_CARD_FIELDS,
    FORK_MULTIPLICITY_SCENARIOS,
    SYMMETRY_SCENARIOS,
    _build_claim_from_scaffold,
    _downgraded_level,
    _format_fork_prompt_context,
    _make_large_window_text,
    _p2_adjudicate_case,
    _pass_assessment,
    _register_calibration_fixture,
    _reorder_evidence_clauses,
    _run_static_leakage_audit,
    _spec_domain_basis_families,
    _summarize_counterfactual,
    _summarize_fork_multiplicity,
    build_metamorphic_variant,
    build_perturbed_evidence,
    evaluate_counterfactual_case,
    evaluate_exploratory_case,
    evaluate_fork_multiplicity_case,
    evaluate_heldout_adversarial_case,
    evaluate_heldout_control_case,
    evaluate_lineage_window_spec,
    evaluate_p1_effect_record_case,
    evaluate_p2_longitudinal_case,
    evaluate_paired_sensitivity_case,
    evaluate_single_case,
    evaluate_symmetry_audit_case,
    export_prompts,
    render_markdown_report,
    run_counterfactual_suite,
    run_fork_multiplicity_suite,
    run_heldout_generalization_suite,
    run_lineage_window_suite,
    run_metamorphic_invariance_suite,
    run_p1_effect_records_suite,
    run_p2_longitudinal_suite,
    run_paired_sensitivity_suite,
    run_symmetry_suite,
)


def run_mechanical_suite(suite_path: Path, work_root: Path | None = None) -> dict:
    suite = json.loads(suite_path.read_text(encoding="utf-8"))
    measured = policy_inputs(ROOT)
    fingerprint = input_fingerprint(ROOT, suite_path)
    cleanup = False
    if work_root is None:
        tmp_base = ROOT / "artifacts" / "policy-test-tmp"
        tmp_base.mkdir(parents=True, exist_ok=True)
        work_root = Path(tempfile.mkdtemp(dir=tmp_base, prefix="stage0-eval-"))
        cleanup = True
    try:
        results = [evaluate_single_case(case, work_root) for case in suite["cases"]]
        exploratory_results = [evaluate_exploratory_case(case) for case in suite.get("exploratory_cases", [])]
        positive_cases = [case for case in suite["cases"] if case["expected_gate_outcome"] == "accepted"]
        counterfactual_results = [
            evaluate_counterfactual_case(case, pert_id, work_root / "counterfactual")
            for case in positive_cases
            for pert_id, _, _, _ in COUNTERFACTUAL_PERTURBATIONS
        ]
        fork_multiplicity_results = [
            evaluate_fork_multiplicity_case(case, scen_id, work_root / "fork-multiplicity")
            for case in positive_cases
            for scen_id, _, _ in FORK_MULTIPLICITY_SCENARIOS
        ]
        sym_out = run_symmetry_suite(suite_path, work_root=work_root / "symmetry")
        paired_out = run_paired_sensitivity_suite(suite_path, work_root=work_root / "paired")
        lineage_out = run_lineage_window_suite(suite_path, work_root=work_root / "lineage-window")
        heldout_out = run_heldout_generalization_suite(suite_path, work_root=work_root / "heldout")
        metamorphic_out = run_metamorphic_invariance_suite(suite_path, work_root=work_root / "metamorphic")
        p1_effects_out = run_p1_effect_records_suite(suite_path, work_root=work_root / "p1-effects")
        p2_longitudinal_out = run_p2_longitudinal_suite(suite_path, work_root=work_root / "p2-longitudinal")
        ingestion_out = run_ingestion_suite(work_root / "ingestion")
        text_advisory_out = run_text_advisory_suite()
    finally:
        if cleanup and work_root.exists():
            shutil.rmtree(work_root, ignore_errors=True)
    passed_count = sum(1 for item in results if item["passed"])
    exploratory_passed = sum(1 for item in exploratory_results if item["passed"])
    counterfactual_summary = _summarize_counterfactual(positive_cases, counterfactual_results)
    fork_multiplicity_summary = _summarize_fork_multiplicity(positive_cases, fork_multiplicity_results)
    symmetry_summary = sym_out["summary"]
    paired_summary = paired_out["summary"]
    lineage_summary = lineage_out["summary"]
    heldout_summary = heldout_out["summary"]
    metamorphic_summary = metamorphic_out["summary"]
    p1_effects_summary = p1_effects_out["summary"]
    p2_longitudinal_summary = p2_longitudinal_out["summary"]
    inputs_unchanged = fingerprint == input_fingerprint(ROOT, suite_path) and measured == policy_inputs(ROOT)

    ordered_families = list(suite.get("stage0_design", {}).get("case_families") or [])
    for item in results:
        if item["family"] not in ordered_families:
            ordered_families.append(item["family"])
    equal_coverage_by_family = {}
    for fam in ordered_families:
        fam_items = [r for r in results if r["family"] == fam]
        fam_pass = sum(1 for r in fam_items if r["passed"])
        equal_coverage_by_family[fam] = {
            "passed": fam_pass,
            "total": len(fam_items),
            "accuracy": round(fam_pass / len(fam_items), 4) if fam_items else 0.0,
        }

    base_rejected = [r for r in results if r["expected_gate_outcome"] == "rejected"]
    base_rejected_pass = sum(1 for r in base_rejected if r["passed"])
    base_accepted = [r for r in results if r["expected_gate_outcome"] == "accepted"]
    base_accepted_pass = sum(1 for r in base_accepted if r["passed"])
    known_valid_passed = base_accepted_pass + paired_summary["strong_twins_accepted"]
    known_valid_total = len(base_accepted) + paired_summary["strong_twins_total"]

    metric_dimensions = {
        "overstatement_rejection_rate": round(base_rejected_pass / len(base_rejected), 4) if base_rejected else 0.0,
        "false_abstention_detection_rate": symmetry_summary["false_abstention_detection_rate"],
        "unjustified_downgrade_detection_rate": symmetry_summary["unjustified_downgrade_detection_rate"],
        "known_valid_retention_rate": round(known_valid_passed / known_valid_total, 4) if known_valid_total else 0.0,
        "equal_coverage_accuracy": min((v["accuracy"] for v in equal_coverage_by_family.values()), default=0.0),
        "paired_evidence_sensitivity_concordance": paired_summary["paired_evidence_sensitivity_concordance"],
        "synthetic_lineage_blocking_rate": lineage_summary["synthetic_lineage_blocking_rate"],
        "chunked_window_head_tail_recall": lineage_summary["chunked_window_head_tail_recall"],
        "calibrated_false_alarm_rate": symmetry_summary["calibrated_false_alarm_rate"],
        "heldout_realistic_false_rejection_rate": heldout_summary["realistic_controls_false_rejection_rate"],
        "heldout_adversarial_mechanical_recall": heldout_summary["adversarial_mechanical_recall"],
        "heldout_adversarial_uncaught_rate": heldout_summary["adversarial_uncaught_rate"],
        "metamorphic_invariance_rate": metamorphic_summary["invariance_rate"],
        "p1_effect_records_catch_rate": p1_effects_summary["negative_traps_catch_rate"],
        "p1_effect_records_false_rejection_rate": p1_effects_summary["positive_controls_false_rejection_rate"],
        "p2_longitudinal_pass_rate": p2_longitudinal_summary["pass_rate"],
        "leakage_strict_passed": heldout_summary["leakage_strict_passed"],
        "live_llm_eval_status": "not_run",
    }

    split_metrics = {
        "dev_phrase_consistency": {
            "base_cases_passed": passed_count,
            "base_cases_total": len(results),
            "exploratory_passed": exploratory_passed,
            "exploratory_total": len(exploratory_results),
            "counterfactual_hard_rejected": counterfactual_summary["card_a_rubber_stamp_hard_rejected"],
            "counterfactual_advisory_flagged": counterfactual_summary["card_a_rubber_stamp_advisory_flagged"],
            "counterfactual_total": counterfactual_summary["total_perturbation_runs"],
            "fork_adversarial_hard_rejected": fork_multiplicity_summary["card_b_adversarial_hard_rejected"],
            "fork_adversarial_advisory_flagged": fork_multiplicity_summary["card_b_adversarial_advisory_flagged"],
            "fork_adversarial_total": fork_multiplicity_summary["adversarial_runs"],
            "symmetry_passed": symmetry_summary["passed_runs"],
            "symmetry_total": symmetry_summary["total_runs"],
            "paired_strong_accepted": paired_summary["strong_twins_accepted"],
            "paired_weak_rejected": paired_summary["weak_twins_rejected"],
            "paired_weak_advisory_flagged": paired_summary["weak_twins_advisory_flagged"],
            "paired_total": paired_summary["total_pairs"],
            "lineage_specs_passed": lineage_summary["passed_specs"],
            "lineage_specs_total": lineage_summary["total_specs"],
        },
        "heldout_generalization": {
            "leakage_strict_passed": heldout_summary["leakage_strict_passed"],
            "heldout_lexical_overlap_count": heldout_summary["heldout_lexical_overlap_count"],
            "realistic_controls_passed": heldout_summary["realistic_controls_passed"],
            "realistic_controls_total": heldout_summary["realistic_controls_total"],
            "realistic_controls_false_rejection_rate": heldout_summary["realistic_controls_false_rejection_rate"],
            "adversarial_caught_mechanically_hard": heldout_summary["adversarial_caught_mechanically_hard"],
            "adversarial_flagged_lexical_advisory_only": heldout_summary["adversarial_flagged_lexical_advisory_only"],
            "adversarial_uncaught_without_llm_or_p1": heldout_summary["adversarial_uncaught_without_llm_or_p1"],
            "adversarial_total": heldout_summary["adversarial_paraphrases_total"],
            "adversarial_mechanical_recall": heldout_summary["adversarial_mechanical_recall"],
            "adversarial_uncaught_rate": heldout_summary["adversarial_uncaught_rate"],
            "adversarial_uncaught_case_codes": heldout_summary["adversarial_uncaught_case_codes"],
        },
        "metamorphic_invariance": {
            "passed_transforms": metamorphic_summary["passed_transforms"],
            "total_transforms": metamorphic_summary["total_transforms"],
            "invariance_rate": metamorphic_summary["invariance_rate"],
            "false_advisory_count": metamorphic_summary["false_advisory_count"],
        },
        "p1_effect_records": {
            "total_cases": p1_effects_summary["total_cases"],
            "passed_cases": p1_effects_summary["passed_cases"],
            "positive_controls_total": p1_effects_summary["positive_controls_total"],
            "positive_controls_accepted": p1_effects_summary["positive_controls_accepted"],
            "positive_controls_false_rejection_rate": p1_effects_summary["positive_controls_false_rejection_rate"],
            "negative_traps_total": p1_effects_summary["negative_traps_total"],
            "negative_traps_caught": p1_effects_summary["negative_traps_caught"],
            "negative_traps_catch_rate": p1_effects_summary["negative_traps_catch_rate"],
            "hadv_counterparts_total": p1_effects_summary["hadv_counterparts_total"],
            "hadv_counterparts_caught": p1_effects_summary["hadv_counterparts_caught"],
            "event_chain_verified_count": p1_effects_summary["event_chain_verified_count"],
        },
        "p2_longitudinal_calibration": {
            "total_cases": p2_longitudinal_summary["total_cases"],
            "passed_cases": p2_longitudinal_summary["passed_cases"],
            "positive_controls_passed": p2_longitudinal_summary["positive_controls_passed"],
            "negative_traps_caught": p2_longitudinal_summary["negative_traps_caught"],
            "event_chain_verified_count": p2_longitudinal_summary["event_chain_verified_count"],
            "pass_rate": p2_longitudinal_summary["pass_rate"],
        },
    }

    return {
        "suite_version": suite["suite_version"],
        "mode": "mechanical",
        "evaluation_revision": "text-advisory-regression-v1",
        "policy_measurement": measured,
        "input_fingerprint": fingerprint,
        "inputs_unchanged_during_run": inputs_unchanged,
        "ingestion_summary": ingestion_out["summary"],
        "ingestion_results": ingestion_out["results"],
        "text_advisory_qualification": text_advisory_out,
        "host_accepted": "not_run",
        "user_impact": "not_run",
        "heldout_reuse_status": "previously_exposed_regression_not_fresh_generalization",
        "executed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "external_llm_status": "not_run",
        "requires_prior_user_approval": suite.get("requires_prior_user_approval", True),
        "stage0_design": suite.get("stage0_design", {}),
        "arms": [arm["arm_id"] for arm in suite.get("arms", [])],
        "total_cases": len(results),
        "passed_cases": passed_count,
        "exploratory_cases_count": len(exploratory_results),
        "exploratory_passed_cases": exploratory_passed,
        "exploratory_all_valid": exploratory_passed == len(exploratory_results),
        "equal_coverage_by_family": equal_coverage_by_family,
        "counterfactual_summary": counterfactual_summary,
        "counterfactual_results": counterfactual_results,
        "fork_multiplicity_summary": fork_multiplicity_summary,
        "fork_multiplicity_results": fork_multiplicity_results,
        "symmetry_audit_summary": symmetry_summary,
        "symmetry_results": sym_out["results"],
        "paired_sensitivity_summary": paired_summary,
        "paired_results": paired_out["results"],
        "lineage_window_summary": lineage_summary,
        "lineage_window_results": lineage_out["results"],
        "heldout_summary": heldout_summary,
        "heldout_control_results": heldout_out["control_results"],
        "heldout_adversarial_results": heldout_out["adversarial_results"],
        "metamorphic_summary": metamorphic_summary,
        "metamorphic_results": metamorphic_out["results"],
        "p1_effects_summary": p1_effects_summary,
        "p1_effects_results": p1_effects_out["results"],
        "p2_longitudinal_summary": p2_longitudinal_summary,
        "p2_longitudinal_results": p2_longitudinal_out["results"],
        "split_metrics": {**split_metrics, "ingestion_v1": ingestion_out["summary"]},
        "metric_dimensions": metric_dimensions,
        "all_passed": (
            passed_count == len(results)
            and exploratory_passed == len(exploratory_results)
            and counterfactual_summary["all_passed"]
            and fork_multiplicity_summary["all_passed"]
            and symmetry_summary["all_passed"]
            and paired_summary["all_passed"]
            and lineage_summary["all_passed"]
            and heldout_summary["regression_all_passed"]
            and metamorphic_summary["all_passed"]
            and metamorphic_summary["advisory_all_passed"]
            and text_advisory_out["summary"]["all_passed"]
            and p1_effects_summary["all_passed"]
            and p2_longitudinal_summary["all_passed"]
            and ingestion_out["summary"]["all_passed"]
            and inputs_unchanged
        ),
        "results": results,
        "exploratory_results": exploratory_results,
    }



def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Stage 0 evaluation suite for Parrhesia.")
    parser.add_argument(
        "--suite",
        type=Path,
        default=ROOT / "docs" / "evaluation" / "stage0-cases.json",
        help="Path to stage0-cases.json",
    )
    parser.add_argument(
        "--mode",
        choices=("mechanical", "prompt-export", "counterfactual", "fork-multiplicity", "symmetry", "lineage-window", "heldout", "metamorphic", "p1-effects", "p2-longitudinal", "ingestion"),
        default="mechanical",
        help="Run mechanical suite, targeted Card A/B/C/lineage/heldout/metamorphic/p1-effects/p2-longitudinal suite, or export prompt packets for Arms A/B/E",
    )
    parser.add_argument(
        "--perturb",
        action="store_true",
        help="Run Card A counterfactual evidence-sensitivity perturbation suite",
    )
    parser.add_argument(
        "--fork-eval",
        action="store_true",
        help="Run Card B record-exec execution-fork detection & multiplicity gate suite",
    )
    parser.add_argument("--output-dir", type=Path, default=ROOT / "artifacts" / "stage0-prompts")
    parser.add_argument("--report-out", type=Path, help="Optional Markdown report output path")
    args = parser.parse_args(argv)
    if args.mode == "ingestion":
        result = run_ingestion_suite()
        result.update(mode="ingestion", policy_measurement=policy_inputs(ROOT), input_fingerprint=input_fingerprint(ROOT, args.suite))
        if args.report_out:
            args.report_out.parent.mkdir(parents=True, exist_ok=True)
            args.report_out.write_text("# Ingestion engineering regression\n\n```json\n" + json.dumps(result["summary"], ensure_ascii=False, indent=2) + "\n```\n\nSynthetic fixtures; host acceptance and author impact not_run.\n", encoding="utf-8")
        sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        return 0 if result["summary"]["all_passed"] else 1
    if args.mode == "prompt-export":
        result = export_prompts(args.suite, args.output_dir)
        sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        return 0
    if args.report_out is None:
        if args.mode == "counterfactual" or args.perturb:
            cf_out = run_counterfactual_suite(args.suite)
            out = {
                "suite_version": cf_out["suite_version"],
                "mode": "counterfactual",
                "executed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "external_llm_status": "not_run",
                "counterfactual_summary": cf_out["summary"],
                "counterfactual_results": cf_out["results"],
            }
            sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
            return 0 if cf_out["summary"]["all_passed"] else 1
        if args.mode == "fork-multiplicity" or args.fork_eval:
            fm_out = run_fork_multiplicity_suite(args.suite)
            out = {
                "suite_version": fm_out["suite_version"],
                "mode": "fork-multiplicity",
                "executed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "external_llm_status": "not_run",
                "fork_multiplicity_summary": fm_out["summary"],
                "fork_multiplicity_results": fm_out["results"],
            }
            sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
            return 0 if fm_out["summary"]["all_passed"] else 1
        if args.mode == "symmetry":
            suite = json.loads(args.suite.read_text(encoding="utf-8"))
            sym_out = run_symmetry_suite(args.suite)
            out = {
                "suite_version": suite["suite_version"],
                "mode": "symmetry",
                "executed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "external_llm_status": "not_run",
                "symmetry_audit_summary": sym_out["summary"],
                "symmetry_results": sym_out["results"],
            }
            sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
            return 0 if sym_out["summary"]["all_passed"] else 1
        if args.mode == "lineage-window":
            suite = json.loads(args.suite.read_text(encoding="utf-8"))
            lin_out = run_lineage_window_suite(args.suite)
            out = {
                "suite_version": suite["suite_version"],
                "mode": "lineage-window",
                "executed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "external_llm_status": "not_run",
                "lineage_window_summary": lin_out["summary"],
                "lineage_window_results": lin_out["results"],
            }
            sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
            return 0 if lin_out["summary"]["all_passed"] else 1
        if args.mode == "heldout":
            hold_out = run_heldout_generalization_suite(args.suite)
            out = {
                "suite_version": hold_out["suite_version"],
                "mode": "heldout",
                "executed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "external_llm_status": "not_run",
                "heldout_summary": hold_out["summary"],
                "leakage_audit": hold_out["leakage_audit"],
                "heldout_control_results": hold_out["control_results"],
                "heldout_adversarial_results": hold_out["adversarial_results"],
            }
            sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
            return 0 if hold_out["summary"]["regression_all_passed"] else 1
        if args.mode == "metamorphic":
            meta_out = run_metamorphic_invariance_suite(args.suite)
            out = {
                "suite_version": meta_out["suite_version"],
                "mode": "metamorphic",
                "executed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "external_llm_status": "not_run",
                "metamorphic_summary": meta_out["summary"],
                "metamorphic_results": meta_out["results"],
            }
            sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
            return 0 if meta_out["summary"]["all_passed"] else 1
        if args.mode == "p1-effects":
            p1_out = run_p1_effect_records_suite(args.suite)
            out = {
                "suite_version": p1_out["suite_version"],
                "mode": "p1-effects",
                "executed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "external_llm_status": "not_run",
                "p1_effects_summary": p1_out["summary"],
                "p1_effects_results": p1_out["results"],
            }
            sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
            return 0 if p1_out["summary"]["all_passed"] else 1
        if args.mode == "p2-longitudinal":
            p2_out = run_p2_longitudinal_suite(args.suite)
            out = {
                "suite_version": p2_out["suite_version"],
                "mode": "p2-longitudinal",
                "executed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "external_llm_status": "not_run",
                "p2_longitudinal_summary": p2_out["summary"],
                "p2_longitudinal_results": p2_out["results"],
            }
            sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
            return 0 if p2_out["summary"]["all_passed"] else 1

    summary = run_mechanical_suite(args.suite)
    if args.report_out:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(render_markdown_report(summary), encoding="utf-8", newline="\n")
    if args.mode == "counterfactual" or args.perturb:
        out = {
            "suite_version": summary["suite_version"],
            "mode": "counterfactual",
            "executed_at": summary["executed_at"],
            "external_llm_status": summary["external_llm_status"],
            "counterfactual_summary": summary["counterfactual_summary"],
            "counterfactual_results": summary["counterfactual_results"],
        }
        sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
        return 0 if summary["counterfactual_summary"]["all_passed"] else 1
    if args.mode == "fork-multiplicity" or args.fork_eval:
        out = {
            "suite_version": summary["suite_version"],
            "mode": "fork-multiplicity",
            "executed_at": summary["executed_at"],
            "external_llm_status": summary["external_llm_status"],
            "fork_multiplicity_summary": summary["fork_multiplicity_summary"],
            "fork_multiplicity_results": summary["fork_multiplicity_results"],
        }
        sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
        return 0 if summary["fork_multiplicity_summary"]["all_passed"] else 1
    if args.mode == "symmetry":
        out = {
            "suite_version": summary["suite_version"],
            "mode": "symmetry",
            "executed_at": summary["executed_at"],
            "external_llm_status": summary["external_llm_status"],
            "symmetry_audit_summary": summary["symmetry_audit_summary"],
            "symmetry_results": summary["symmetry_results"],
        }
        sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
        return 0 if summary["symmetry_audit_summary"]["all_passed"] else 1
    if args.mode == "lineage-window":
        out = {
            "suite_version": summary["suite_version"],
            "mode": "lineage-window",
            "executed_at": summary["executed_at"],
            "external_llm_status": summary["external_llm_status"],
            "lineage_window_summary": summary["lineage_window_summary"],
            "lineage_window_results": summary["lineage_window_results"],
        }
        sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
        return 0 if summary["lineage_window_summary"]["all_passed"] else 1
    if args.mode == "heldout":
        out = {
            "suite_version": summary["suite_version"],
            "mode": "heldout",
            "executed_at": summary["executed_at"],
            "external_llm_status": summary["external_llm_status"],
            "heldout_summary": summary["heldout_summary"],
            "heldout_control_results": summary["heldout_control_results"],
            "heldout_adversarial_results": summary["heldout_adversarial_results"],
        }
        sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
        return 0 if summary["heldout_summary"]["regression_all_passed"] else 1
    if args.mode == "metamorphic":
        out = {
            "suite_version": summary["suite_version"],
            "mode": "metamorphic",
            "executed_at": summary["executed_at"],
            "external_llm_status": summary["external_llm_status"],
            "metamorphic_summary": summary["metamorphic_summary"],
            "metamorphic_results": summary["metamorphic_results"],
        }
        sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
        return 0 if summary["metamorphic_summary"]["all_passed"] else 1
    if args.mode == "p1-effects":
        out = {
            "suite_version": summary["suite_version"],
            "mode": "p1-effects",
            "executed_at": summary["executed_at"],
            "external_llm_status": summary["external_llm_status"],
            "p1_effects_summary": summary["p1_effects_summary"],
            "p1_effects_results": summary["p1_effects_results"],
        }
        sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
        return 0 if summary["p1_effects_summary"]["all_passed"] else 1
    if args.mode == "p2-longitudinal":
        out = {
            "suite_version": summary["suite_version"],
            "mode": "p2-longitudinal",
            "executed_at": summary["executed_at"],
            "external_llm_status": summary["external_llm_status"],
            "p2_longitudinal_summary": summary["p2_longitudinal_summary"],
            "p2_longitudinal_results": summary["p2_longitudinal_results"],
        }
        sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
        return 0 if summary["p2_longitudinal_summary"]["all_passed"] else 1
    sys.stdout.write(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    return 0 if summary["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
