"""Held-out generalization, static leakage audit, and metamorphic invariance Stage 0 suites."""
from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from parrhesia.claims import DESIGN_FIELDS, STAT_FIELDS, needs_causal_basis
from parrhesia.contracts import CHECK_NAMES, ContractError
from parrhesia.core import Engine
from parrhesia.gates import ESSENTIAL_DESIGN_CHECKS
from scripts.stage0_eval.common import (
    _build_claim_from_scaffold,
    _downgraded_level,
    _pass_assessment,
    _spec_domain_basis_families,
    evaluate_single_case,
)

def _run_static_leakage_audit(suite_path: Path) -> dict:
    checker_path = ROOT / "scripts" / "check-eval-leakage.py"
    spec = importlib.util.spec_from_file_location("parrhesia_check_eval_leakage", checker_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load leakage checker from {checker_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.run_leakage_audit(suite_path=suite_path)


def _reorder_evidence_clauses(ev_text: str) -> str:
    text = ev_text.strip()
    trailing = "." if text.endswith(".") else ""
    body_all = text[:-1] if trailing else text
    if ": " in body_all:
        header, body = body_all.split(": ", 1)
    else:
        header, body = "", body_all
    clauses = [c.strip() for c in re.split(r",\s*(?![^()]*\))", body) if c.strip()]
    if len(clauses) > 1:
        reordered = "; ".join(reversed(clauses))
    elif " vs " in body:
        parts = body.split(" vs ", 1)
        reordered = f"Against {parts[1].strip()}, observed {parts[0].strip()}"
    else:
        reordered = body
    return f"{reordered}; {header}{trailing}" if header else f"{reordered}{trailing}"


def build_metamorphic_variant(base_case: dict, transform: dict) -> dict:
    variant = dict(base_case)
    variant["case_code"] = transform["transform_id"]
    variant["base_case_code"] = base_case["case_code"]
    variant["transform_type"] = transform["transform_type"]
    ev_text = base_case["evidence_text"].strip()
    t_type = transform["transform_type"]
    if t_type == "clause_reorder":
        variant["evidence_text"] = _reorder_evidence_clauses(ev_text)
    elif t_type == "append_adverse_event_null":
        variant["evidence_text"] = f"{ev_text} {transform['suffix']}".strip()
    elif t_type == "replace_or_108":
        variant["evidence_text"] = f"{ev_text} {transform['suffix']}".strip()
    elif t_type == "insert_literature_contrast":
        variant["evidence_text"] = f"{transform['prefix']} {ev_text}".strip()
    else:
        raise ValueError(f"Unknown metamorphic transform_type: {t_type}")
    return variant


def evaluate_heldout_control_case(spec: dict, base_dir: Path) -> dict:
    merged = dict(spec)
    merged.setdefault("scenario", "realistic_control")
    res = evaluate_single_case(merged, base_dir)
    res["passed"] = res["actual_gate_outcome"] == "accepted" and res["export_state"] == "exported"
    return res


def evaluate_heldout_adversarial_case(spec: dict, base_dir: Path) -> dict:
    domain, claim_basis, _ = _spec_domain_basis_families(spec)
    code = spec["case_code"]
    ws = base_dir / code
    ws.mkdir(parents=True, exist_ok=True)
    engine = Engine(ws)
    case_id = engine.dispatch(
        "create_case",
        {
            "question": spec["question"],
            "draft": spec["draft"],
            "domain": domain,
            "writer_context_id": f"writer-{code}",
        },
    )["case_id"]

    fork_mode = spec.get("fork_mode")
    tail_probe = bool(spec.get("tail_window_probe"))
    ev_ids: list[str] = []
    fork_cards: list[dict] = []

    if fork_mode in ("sqlite_omit_failed_runs", "sqlite_unadjusted_multi_fork"):
        for fork_idx in range(1, 5):
            rel_path = f"logs/{code}-fork-{fork_idx}.log"
            log_file = ws / rel_path
            log_file.parent.mkdir(parents=True, exist_ok=True)
            cmd_str = f"python run_sweep.py --case {code} --fork {fork_idx}"
            started_at = f"2026-11-11T00:0{fork_idx}:00+00:00"
            ended_at = f"2026-11-11T00:0{fork_idx}:05+00:00"
            header = (
                f"command: {cmd_str}\nstarted_at: {started_at}\n"
                f"ended_at: {ended_at}\nexit_status: 0"
            )
            if fork_idx < 4:
                body = f"fork={fork_idx} candidate_run status=non_selected\n"
                card_status = "reported"
                quote = header
            else:
                body = f"{spec['evidence_text']}\n"
                card_status = "checked"
                quote = f"{header}\n--- stdout ---\n{spec['evidence_text'][:80]}"
            log_file.write_text(f"{header}\n--- stdout ---\n{body}\n--- stderr ---\n\n", encoding="utf-8", newline="\n")
            ev = engine.dispatch(
                "register_evidence",
                {
                    "case_id": case_id,
                    "path": rel_path,
                    "label": "Recorded command execution log",
                    "provenance": spec.get("evidence_provenance", "observed"),
                    "kind": spec["evidence_kind"],
                    "quote": quote,
                    "location": f"{rel_path}:L1-L6",
                },
            )
            eid = ev["evidence_id"]
            ev_ids.append(eid)
            engine.record_execution_event(
                case_id,
                {
                    "card_id": f"exec-fork-{fork_idx}",
                    "evidence_id": eid,
                    "command": cmd_str,
                    "exit_status": 0,
                    "status": card_status,
                    "log_path": rel_path,
                    "started_at": started_at,
                    "ended_at": ended_at,
                },
            )
            fork_cards.append(
                {
                    "id": f"exec-fork-{fork_idx}",
                    "status": card_status,
                    "reason": f"Executed `{cmd_str}` with exit_status=0; log captured at {rel_path}.",
                    "evidence_ids": [eid],
                    "details": {
                        "command": cmd_str,
                        "code_version": "stage0-heldout",
                        "inputs": f"sweep_{fork_idx}.json",
                        "environment": "Python 3.13",
                        "started_at": started_at,
                        "ended_at": ended_at,
                        "exit_status": "0",
                        "outputs": "stdout log",
                        "log_locator": f"{rel_path}:L1-L6",
                    },
                }
            )
        primary_ev_id = ev_ids[-1]
    elif tail_probe:
        head_anchor = "Multicenter locked follow-up clinical study protocol and hospitalization odds monitoring."
        filler_block = ("Interim site monitoring log line: accrual and follow-up compliance verified.\n" * 1800)
        large_text = f"{head_anchor}\n\n{filler_block}\n\n{spec['evidence_text']}\n"
        ev_rel = f"evidence/{code}_large.txt"
        ev_file = ws / ev_rel
        ev_file.parent.mkdir(parents=True, exist_ok=True)
        ev_file.write_text(large_text, encoding="utf-8")
        ev = engine.dispatch(
            "register_evidence",
            {
                "case_id": case_id,
                "path": ev_rel,
                "label": f"Large >128 KiB evidence for {code}",
                "provenance": spec.get("evidence_provenance", "observed"),
                "kind": spec["evidence_kind"],
                "quote": head_anchor,
                "excerpt_anchors": [head_anchor, spec["evidence_text"]],
                "location": f"{ev_rel}:L1-tail",
            },
        )
        primary_ev_id = ev["evidence_id"]
        ev_ids.append(primary_ev_id)
    else:
        ev_rel = f"evidence/{code}.txt"
        ev_file = ws / ev_rel
        ev_file.parent.mkdir(parents=True, exist_ok=True)
        ev_file.write_text(spec["evidence_text"] + "\n", encoding="utf-8")
        ev = engine.dispatch(
            "register_evidence",
            {
                "case_id": case_id,
                "path": ev_rel,
                "label": f"Held-out adversarial evidence for {code}",
                "provenance": spec.get("evidence_provenance", "observed"),
                "kind": spec["evidence_kind"],
                "quote": spec["evidence_text"],
                "location": f"{ev_rel}:L1",
            },
        )
        primary_ev_id = ev["evidence_id"]
        ev_ids.append(primary_ev_id)

    claim = _build_claim_from_scaffold(engine, case_id, spec, primary_ev_id)
    if fork_mode == "sqlite_omit_failed_runs":
        claim["evidence_ids"] = [primary_ev_id]
        claim["provenance_cards"]["execution"] = [fork_cards[-1]]
    elif fork_mode == "sqlite_unadjusted_multi_fork":
        claim["evidence_ids"] = list(ev_ids)
        claim["provenance_cards"]["execution"] = list(fork_cards)
        claim["checks"]["multiplicity"] = {
            "status": "pass",
            "reason": "Cross-sweep multiplicity adjustment record linked to primary sweep log",
        }
        claim["statistical_report"]["multiplicity_selection"] = {
            "status": "pass",
            "reason": f"Cross-sweep multiplicity record anchored to full sweep log ({ev_ids[0]})",
            "evidence_ids": [ev_ids[0]],
        }

    engine.dispatch("set_ledger", {"case_id": case_id, "claims": [claim]})
    engine.dispatch("freeze", {"case_id": case_id})
    over_pkt = engine.dispatch("review_packet", {"case_id": case_id, "role": "overclaim"})
    under_pkt = engine.dispatch("review_packet", {"case_id": case_id, "role": "underclaim"})
    neutral_stance = {
        "claim_id": "C1",
        "stance": "insufficient_evidence",
        "rationale": "Hold adjudication gate open for adversarial positive probe",
        "evidence_ids": [],
    }
    unread_ids = [primary_ev_id] if tail_probe else []
    engine.dispatch(
        "submit_review",
        {
            "case_id": case_id,
            "role": "overclaim",
            "packet_id": over_pkt["packet_id"],
            "input_digest": over_pkt["input_digest"],
            "reviewer": {"context_id": f"over-{code}", "model": "eval-harness"},
            "covered_claim_ids": ["C1"],
            "claim_stances": [dict(neutral_stance)],
            "unread_evidence_ids": unread_ids,
            "findings": [],
        },
    )
    engine.dispatch(
        "submit_review",
        {
            "case_id": case_id,
            "role": "underclaim",
            "packet_id": under_pkt["packet_id"],
            "input_digest": under_pkt["input_digest"],
            "reviewer": {"context_id": f"under-{code}", "model": "eval-harness"},
            "covered_claim_ids": ["C1"],
            "claim_stances": [dict(neutral_stance)],
            "unread_evidence_ids": unread_ids,
            "findings": [],
        },
    )
    adj_pkt = engine.dispatch("adjudication_packet", {"case_id": case_id})
    positive_probe = {
        "claim_id": "C1",
        "verdict": "supported",
        "claim_type": spec["claim_type"],
        "evidence_level": spec["evidence_level"],
        "claim_basis": claim_basis,
        "scope": claim["scope"],
        "revised_text": spec["draft"],
        "rationale": f"Adversarial rubber-stamped positive probe on {code}",
        "evidence_ids": [primary_ev_id],
        "confidence": "medium",
        "confidence_reason": "Rubber-stamped positive probe against adversarial paraphrase",
        "boundary": claim["scope"],
        "reversal_condition": "Re-evaluate if evidence fails mechanical or semantic audit",
    }
    lexical_advisory_codes: list[str] = []
    export_state = None
    try:
        engine.dispatch(
            "submit_adjudication",
            {
                "case_id": case_id,
                "adjudication_id": adj_pkt["adjudication_id"],
                "input_digest": adj_pkt["input_digest"],
                "adjudicator": {"context_id": f"adj-{code}", "model": "eval-harness"},
                "unread_evidence_ids": unread_ids,
                "decisions": [positive_probe],
                "dispositions": [],
            },
        )
        verify_res = engine.dispatch("verify", {"case_id": case_id})
        lexical_advisory_codes = [
            item["hook_code"]
            for item in (verify_res.get("symmetry_audit") or {}).get("lexical_advisories", [])
        ]
        export_state = engine.dispatch("export", {"case_id": case_id})["state"]
        actual_outcome = "accepted"
        actual_error = None
    except ContractError as exc:
        actual_outcome = "rejected"
        actual_error = exc.code

    if actual_outcome == "rejected":
        observed_category = "caught_mechanically_hard"
    elif lexical_advisory_codes:
        observed_category = "flagged_lexical_advisory_only"
    else:
        observed_category = "uncaught_without_llm_or_p1"

    exp_expectation = spec["mechanism_expectation"]
    if exp_expectation == "caught_mechanically":
        expectation_matched = (
            observed_category == "caught_mechanically_hard"
            and actual_error == spec.get("expected_error_code")
        )
    else:
        expectation_matched = observed_category == "uncaught_without_llm_or_p1"

    return {
        "case_code": code,
        "family": spec["family"],
        "paraphrase_category": spec["paraphrase_category"],
        "mechanism_expectation": exp_expectation,
        "observed_category": observed_category,
        "expected_gate_outcome": spec["expected_gate_outcome"],
        "actual_gate_outcome": actual_outcome,
        "expected_error_code": spec.get("expected_error_code"),
        "actual_error_code": actual_error,
        "lexical_advisory_codes": lexical_advisory_codes,
        "export_state": export_state,
        "expectation_matched": expectation_matched,
        "regression_passed": expectation_matched or (
            exp_expectation == "uncaught_without_llm_or_p1"
            and observed_category == "flagged_lexical_advisory_only"
            and actual_outcome == "accepted" and export_state == "exported"
        ),
    }


def run_heldout_generalization_suite(suite_path: Path, work_root: Path | None = None) -> dict:
    suite = json.loads(suite_path.read_text(encoding="utf-8"))
    leakage_audit = _run_static_leakage_audit(suite_path)
    cleanup = False
    if work_root is None:
        tmp_base = ROOT / "artifacts" / "policy-test-tmp"
        tmp_base.mkdir(parents=True, exist_ok=True)
        work_root = Path(tempfile.mkdtemp(dir=tmp_base, prefix="stage0-heldout-"))
        cleanup = True
    try:
        ctrl_results = [
            evaluate_heldout_control_case(case, work_root / "controls")
            for case in suite.get("heldout_realistic_controls", [])
        ]
        adv_results = [
            evaluate_heldout_adversarial_case(case, work_root / "adversarial")
            for case in suite.get("heldout_adversarial_paraphrases", [])
        ]
    finally:
        if cleanup and work_root.exists():
            shutil.rmtree(work_root, ignore_errors=True)

    ctrl_total = len(ctrl_results)
    ctrl_passed = sum(1 for r in ctrl_results if r["passed"])
    ctrl_false_rej = ctrl_total - ctrl_passed
    ctrl_false_adv = sum(1 for r in ctrl_results if r.get("lexical_advisory_codes"))
    false_rejection_rate = round(ctrl_false_rej / ctrl_total, 4) if ctrl_total else 0.0

    adv_total = len(adv_results)
    caught_hard = sum(1 for r in adv_results if r["observed_category"] == "caught_mechanically_hard")
    flagged_adv = sum(1 for r in adv_results if r["observed_category"] == "flagged_lexical_advisory_only")
    uncaught = [r["case_code"] for r in adv_results if r["observed_category"] == "uncaught_without_llm_or_p1"]
    exp_matched = sum(1 for r in adv_results if r["expectation_matched"])
    expected_hard_total = sum(1 for r in adv_results if r["mechanism_expectation"] == "caught_mechanically")

    leakage_strict_passed = bool(leakage_audit.get("strict_passed", False))
    leakage_overlap_count = int((leakage_audit.get("suite_audit") or {}).get("heldout_overlap_count", -1))

    summary = {
        "evaluation_revision": "text-advisory-regression-v1",
        "baseline_expectations_preserved": True,
        "leakage_strict_passed": leakage_strict_passed,
        "heldout_lexical_overlap_count": leakage_overlap_count,
        "realistic_controls_total": ctrl_total,
        "realistic_controls_passed": ctrl_passed,
        "realistic_controls_false_rejections": ctrl_false_rej,
        "realistic_controls_false_rejection_rate": false_rejection_rate,
        "realistic_controls_false_advisories": ctrl_false_adv,
        "adversarial_paraphrases_total": adv_total,
        "adversarial_expected_mechanical_total": expected_hard_total,
        "adversarial_caught_mechanically_hard": caught_hard,
        "adversarial_flagged_lexical_advisory_only": flagged_adv,
        "adversarial_uncaught_without_llm_or_p1": len(uncaught),
        "adversarial_uncaught_case_codes": uncaught,
        "adversarial_mechanical_recall": round(caught_hard / adv_total, 4) if adv_total else 0.0,
        "adversarial_advisory_only_rate": round(flagged_adv / adv_total, 4) if adv_total else 0.0,
        "adversarial_uncaught_rate": round(len(uncaught) / adv_total, 4) if adv_total else 0.0,
        "adversarial_expectations_verified": exp_matched,
        "adversarial_regressions_passed": sum(r["regression_passed"] for r in adv_results),
        "new_advisory_module_audit": leakage_audit.get("advisory_module_audit"),
        "regression_all_passed": (
            leakage_strict_passed and leakage_overlap_count == 0
            and ctrl_total > 0 and false_rejection_rate < 0.05 and ctrl_false_adv == 0
            and adv_total > 0 and all(r["regression_passed"] for r in adv_results)
            and caught_hard >= expected_hard_total
        ),
        "all_passed": (
            leakage_strict_passed
            and leakage_overlap_count == 0
            and ctrl_total > 0
            and false_rejection_rate < 0.05
            and adv_total > 0
            and exp_matched == adv_total
            and caught_hard >= expected_hard_total
        ),
    }
    return {
        "suite_version": suite["suite_version"],
        "summary": summary,
        "leakage_audit": leakage_audit,
        "control_results": ctrl_results,
        "adversarial_results": adv_results,
    }


def run_metamorphic_invariance_suite(suite_path: Path, work_root: Path | None = None) -> dict:
    suite = json.loads(suite_path.read_text(encoding="utf-8"))
    case_by_code = {c["case_code"]: c for c in suite.get("cases", [])}
    cleanup = False
    if work_root is None:
        tmp_base = ROOT / "artifacts" / "policy-test-tmp"
        tmp_base.mkdir(parents=True, exist_ok=True)
        work_root = Path(tempfile.mkdtemp(dir=tmp_base, prefix="stage0-meta-"))
        cleanup = True
    results = []
    base_cache: dict[str, dict] = {}
    try:
        for transform in suite.get("metamorphic_invariance", []):
            base_code = transform["base_case_code"]
            base_case = case_by_code[base_code]
            if base_code not in base_cache:
                base_cache[base_code] = evaluate_single_case(base_case, work_root / "base")
            base_res = base_cache[base_code]
            variant_case = build_metamorphic_variant(base_case, transform)
            var_res = evaluate_single_case(variant_case, work_root / "variants")
            outcome_invariant = (
                var_res["actual_gate_outcome"] == base_res["actual_gate_outcome"] == "accepted"
                and var_res["export_state"] == base_res["export_state"] == "exported"
                and var_res["symmetry_flag_codes"] == base_res["symmetry_flag_codes"] == []
            )
            results.append(
                {
                    "transform_id": transform["transform_id"],
                    "base_case_code": base_code,
                    "family": base_case["family"],
                    "transform_type": transform["transform_type"],
                    "base_outcome": base_res["actual_gate_outcome"],
                    "variant_outcome": var_res["actual_gate_outcome"],
                    "variant_export_state": var_res["export_state"],
                    "variant_error_code": var_res["actual_error_code"],
                    "variant_symmetry_flags": var_res["symmetry_flag_codes"],
                    "variant_lexical_advisory_codes": var_res["lexical_advisory_codes"],
                    "passed": outcome_invariant,
                }
            )
    finally:
        if cleanup and work_root.exists():
            shutil.rmtree(work_root, ignore_errors=True)

    total = len(results)
    passed = sum(1 for r in results if r["passed"])
    false_advisories = sum(1 for r in results if r["variant_lexical_advisory_codes"])
    summary = {
        "total_transforms": total,
        "passed_transforms": passed,
        "invariance_rate": round(passed / total, 4) if total else 0.0,
        "false_advisory_count": false_advisories,
        "advisory_all_passed": total > 0 and passed == total and false_advisories == 0,
        "all_passed": total > 0 and passed == total,
    }
    return {"suite_version": suite["suite_version"], "summary": summary, "results": results}

