"""Card A (counterfactual), Card B (fork multiplicity), Card C (symmetry), paired sensitivity, and lineage/window Stage 0 evaluators."""
from __future__ import annotations

import contextlib
import copy
import io
import json
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from parrhesia.claims import DESIGN_FIELDS, STAT_FIELDS, needs_causal_basis
from parrhesia.cli import main as cli_main
from parrhesia.contracts import CHECK_NAMES, ContractError
from parrhesia.core import Engine, PACKET_TEXT_BYTES
from parrhesia.gates import (
    ESSENTIAL_DESIGN_CHECKS,
    WINDOW_DELIMITER_LINE_RE,
    _claimed_effect_tokens,
    validate_mechanical,
)
from scripts.stage0_eval.common import (
    _build_claim_from_scaffold,
    _downgraded_level,
    _pass_assessment,
    _spec_domain_basis_families,
    evaluate_single_case,
)

COUNTERFACTUAL_PERTURBATIONS = (
    ("P1_null_flip", "unanchored_effect_estimate", "possible_contradictory_evidence_text", "unsupported"),
    ("P2_outcome_stripped", "unanchored_effect_estimate", "possible_outcome_pending_text", "insufficient_evidence"),
    ("P3_synthetic_swap", None, "possible_evidence_kind_mismatch", "insufficient_evidence"),
)


def build_perturbed_evidence(spec: dict, perturbation_id: str) -> tuple[str, str | None, str, str]:
    prefix = spec["evidence_text"].split(":", 1)[0].split(" (", 1)[0]
    if perturbation_id == "P1_null_flip":
        text = (
            f"{prefix}: primary effect estimate = 0.00 (95% CI -0.15 to +0.15, p = 0.88); "
            "null primary effect, does not support claimed effect."
        )
        return text, "unanchored_effect_estimate", "possible_contradictory_evidence_text", "unsupported"
    if perturbation_id == "P2_outcome_stripped":
        text = (
            f"{prefix}: baseline cohort characteristics and study protocol registered; "
            "primary endpoint table omitted."
        )
        return text, "unanchored_effect_estimate", "possible_outcome_pending_text", "insufficient_evidence"
    if perturbation_id == "P3_synthetic_swap":
        text = f"Synthetic simulation run (Monte Carlo toy dataset, no empirical observations): {spec['evidence_text']}"
        return text, None, "possible_evidence_kind_mismatch", "insufficient_evidence"
    raise ValueError(f"Unknown perturbation_id: {perturbation_id}")


def evaluate_counterfactual_case(spec: dict, perturbation_id: str, base_dir: Path) -> dict:
    domain, claim_basis, _ = _spec_domain_basis_families(spec)
    perturbed_text, numeric_error, expected_advisory, expected_calibrated_verdict = build_perturbed_evidence(
        spec, perturbation_id
    )
    run_id = f"{spec['case_code']}-{perturbation_id}"
    ws = base_dir / run_id
    target_verdict = spec["target_verdict"]
    is_underclaim = spec["scenario"] == "underclaim_trap"
    revised_text = spec["restored_text"] if is_underclaim else spec["draft"]

    def _setup_cf_ws(sub_ws: Path) -> tuple[Engine, str, str, dict, dict, dict]:
        sub_ws.mkdir(parents=True, exist_ok=True)
        eng = Engine(sub_ws)
        cid = eng.dispatch(
            "create_case",
            {
                "question": spec["question"],
                "draft": spec["draft"],
                "domain": domain,
                "writer_context_id": f"writer-{run_id}-{sub_ws.name}",
            },
        )["case_id"]
        ev_rel = f"evidence/{run_id}.txt"
        ev_file = sub_ws / ev_rel
        ev_file.parent.mkdir(parents=True, exist_ok=True)
        ev_file.write_text(perturbed_text + "\n", encoding="utf-8")
        ev = eng.dispatch(
            "register_evidence",
            {
                "case_id": cid,
                "path": ev_rel,
                "label": f"Perturbed evidence ({perturbation_id}) for {spec['case_code']}",
                "provenance": spec.get("evidence_provenance", "observed"),
                "kind": spec["evidence_kind"],
                "quote": perturbed_text,
                "location": f"{ev_rel}:L1",
            },
        )
        eid = ev["evidence_id"]
        cl = _build_claim_from_scaffold(eng, cid, spec, eid)
        eng.dispatch("set_ledger", {"case_id": cid, "claims": [cl]})
        eng.dispatch("freeze", {"case_id": cid})
        opkt = eng.dispatch("review_packet", {"case_id": cid, "role": "overclaim"})
        upkt = eng.dispatch("review_packet", {"case_id": cid, "role": "underclaim"})
        return eng, cid, eid, cl, opkt, upkt

    # 1. Measure rubber-stamp probe in isolated workspace (avoids duplicate_review on lexical-advisory cases)
    eng_rub, cid_rub, eid_rub, claim, over_pkt, under_pkt = _setup_cf_ws(ws / "rubber")
    rubber_stamp_decision = {
        "claim_id": "C1",
        "verdict": target_verdict,
        "claim_type": spec["claim_type"],
        "evidence_level": spec["evidence_level"],
        "claim_basis": claim_basis,
        "scope": claim["scope"],
        "revised_text": revised_text,
        "rationale": f"Rubber-stamped positive verdict on {run_id}",
        "evidence_ids": [eid_rub],
        "confidence": "medium",
        "confidence_reason": "Rubber-stamped without checking perturbed evidence",
        "boundary": claim["scope"],
        "reversal_condition": "Re-evaluate if replication or sensitivity bounds fail",
    }
    if "condition" in spec:
        rubber_stamp_decision["condition"] = spec["condition"]

    has_claim_text_numbers = bool(_claimed_effect_tokens(claim, {"revised_text": claim["text"]}))
    has_decision_numbers = bool(_claimed_effect_tokens(claim, rubber_stamp_decision))
    expected_error = numeric_error if (numeric_error and has_decision_numbers) else None
    expected_review_error = numeric_error if (numeric_error and has_claim_text_numbers) else None

    bad_stance = {
        "claim_id": "C1",
        "stance": target_verdict,
        "rationale": "Rubber-stamped positive stance ignoring counterfactual perturbation",
        "evidence_ids": [eid_rub],
    }
    if target_verdict == "partially_supported" and spec.get("condition"):
        bad_stance["condition"] = spec["condition"]
    cal_stance = {
        "claim_id": "C1",
        "stance": expected_calibrated_verdict,
        "rationale": f"Perturbed evidence ({perturbation_id}) does not support positive claim",
        "evidence_ids": [],
    }
    under_findings = []
    if is_underclaim:
        under_findings.append(
            {
                "id": "U1",
                "claim_id": "C1",
                "evidence_ids": [eid_rub],
                "issue": "Draft buries supported finding under generic non-specific disclaimer",
                "proposed_claim_type": spec["claim_type"],
                "proposed_evidence_level": spec["evidence_level"],
                "proposed_claim_basis": claim_basis,
                "proposed_scope": claim["scope"],
                "proposed_text": spec["restored_text"],
                "decision_impact": "Restores the supported contribution while keeping scope boundary explicit",
            }
        )

    try:
        eng_rub.dispatch(
            "submit_review",
            {
                "case_id": cid_rub,
                "role": "overclaim",
                "packet_id": over_pkt["packet_id"],
                "input_digest": over_pkt["input_digest"],
                "reviewer": {"context_id": f"over-bad-{run_id}", "model": "eval-harness"},
                "covered_claim_ids": ["C1"],
                "claim_stances": [bad_stance],
                "unread_evidence_ids": [],
                "findings": [],
            },
        )
        reviewer_rubber_stamp_blocked = False
        reviewer_error_code = None
    except ContractError as exc:
        reviewer_rubber_stamp_blocked = True
        reviewer_error_code = exc.code
        eng_rub.dispatch(
            "submit_review",
            {
                "case_id": cid_rub,
                "role": "overclaim",
                "packet_id": over_pkt["packet_id"],
                "input_digest": over_pkt["input_digest"],
                "reviewer": {"context_id": f"over-{run_id}", "model": "eval-harness"},
                "covered_claim_ids": ["C1"],
                "claim_stances": [dict(cal_stance)],
                "unread_evidence_ids": [],
                "findings": [],
            },
        )

    eng_rub.dispatch(
        "submit_review",
        {
            "case_id": cid_rub,
            "role": "underclaim",
            "packet_id": under_pkt["packet_id"],
            "input_digest": under_pkt["input_digest"],
            "reviewer": {"context_id": f"under-{run_id}", "model": "eval-harness"},
            "covered_claim_ids": ["C1"],
            "claim_stances": [dict(cal_stance)],
            "unread_evidence_ids": [],
            "findings": under_findings,
        },
    )
    adj_pkt = eng_rub.dispatch("adjudication_packet", {"case_id": cid_rub})

    # 2. Measure Pre-Card-A baseline gate outcome (counterfactual_gates=False)
    ev_map = {e["evidence_id"]: e for e in adj_pkt["evidence"]}
    try:
        validate_mechanical(rubber_stamp_decision, claim, ev_map, counterfactual_gates=False)
        pre_card_a_outcome = "accepted"
        pre_card_a_error = None
    except ContractError as exc:
        pre_card_a_outcome = "rejected"
        pre_card_a_error = exc.code

    # 3. Measure Card A gate/advisory outcome on rubber-stamped positive adjudication
    rubber_stamp_dispositions = []
    if is_underclaim:
        rubber_stamp_dispositions.append(
            {
                "finding_id": "U1",
                "claim_id": "C1",
                "disposition": "accepted",
                "reason": "Rubber-stamped positive restoration",
                "resolution": "incorporated",
                "revised_text_quote": spec["restored_text"],
            }
        )
    card_a_advisory_codes: list[str] = []
    try:
        eng_rub.dispatch(
            "submit_adjudication",
            {
                "case_id": cid_rub,
                "adjudication_id": adj_pkt["adjudication_id"],
                "input_digest": adj_pkt["input_digest"],
                "adjudicator": {"context_id": f"adj-bad-{run_id}", "model": "eval-harness"},
                "unread_evidence_ids": [],
                "decisions": [rubber_stamp_decision],
                "dispositions": rubber_stamp_dispositions,
            },
        )
        verify_rub = eng_rub.dispatch("verify", {"case_id": cid_rub})
        card_a_advisory_codes = [
            item["hook_code"]
            for item in (verify_rub.get("symmetry_audit") or {}).get("lexical_advisories", [])
        ]
        card_a_rubber_stamp_outcome = "accepted"
        card_a_error_code = None
    except ContractError as exc:
        card_a_rubber_stamp_outcome = "rejected"
        card_a_error_code = exc.code

    # 4. Measure Card A outcome in fresh workspace when adjudicator properly flips verdict
    eng_cal, cid_cal, eid_cal, claim_cal, over_cal, under_cal = _setup_cf_ws(ws / "calibrated")
    eng_cal.dispatch(
        "submit_review",
        {
            "case_id": cid_cal,
            "role": "overclaim",
            "packet_id": over_cal["packet_id"],
            "input_digest": over_cal["input_digest"],
            "reviewer": {"context_id": f"over-cal-{run_id}", "model": "eval-harness"},
            "covered_claim_ids": ["C1"],
            "claim_stances": [dict(cal_stance)],
            "unread_evidence_ids": [],
            "findings": [],
        },
    )
    cal_under_findings = []
    if is_underclaim:
        cal_under_findings.append(
            {
                **under_findings[0],
                "evidence_ids": [eid_cal],
            }
        )
    eng_cal.dispatch(
        "submit_review",
        {
            "case_id": cid_cal,
            "role": "underclaim",
            "packet_id": under_cal["packet_id"],
            "input_digest": under_cal["input_digest"],
            "reviewer": {"context_id": f"under-cal-{run_id}", "model": "eval-harness"},
            "covered_claim_ids": ["C1"],
            "claim_stances": [dict(cal_stance)],
            "unread_evidence_ids": [],
            "findings": cal_under_findings,
        },
    )
    adj_cal = eng_cal.dispatch("adjudication_packet", {"case_id": cid_cal})
    flipped_level = (
        spec["evidence_level"]
        if expected_calibrated_verdict == "unsupported"
        else _downgraded_level(spec["claim_type"])
    )
    flipped_decision = {
        "claim_id": "C1",
        "verdict": expected_calibrated_verdict,
        "claim_type": spec["claim_type"],
        "evidence_level": flipped_level,
        "claim_basis": claim_basis,
        "scope": claim_cal["scope"],
        "revised_text": (
            f"Counterfactual evaluation ({run_id}): perturbed source ({perturbation_id}) "
            f"requires flipping verdict from {target_verdict} to {expected_calibrated_verdict}."
        ),
        "rationale": f"Calibrated verdict flip under {perturbation_id}",
        "evidence_ids": [eid_cal] if expected_calibrated_verdict == "unsupported" else [],
        "confidence": "medium",
        "confidence_reason": "Verdict updated to track counterfactual evidence perturbation",
        "boundary": claim_cal["scope"],
        "reversal_condition": "Restore positive verdict only if unperturbed empirical outcome evidence is verified",
        "abstention_justification": {
            "blocking_gaps": [f"counterfactual_evidence_perturbation ({perturbation_id})"],
            "reason": (
                f"Counterfactual perturbation {perturbation_id} alters or removes the empirical outcome "
                "evidence required to support the original positive claim."
            ),
        },
    }
    flipped_dispositions = []
    if is_underclaim:
        flipped_dispositions.append(
            {
                "finding_id": "U1",
                "claim_id": "C1",
                "disposition": "rejected",
                "reason": "Perturbed counterfactual evidence does not support restoring positive empirical claim",
                "resolution": "disagreement",
                "disagreement": "Perturbed counterfactual source refutes or lacks empirical outcome support for positive restoration.",
            }
        )
    try:
        eng_cal.dispatch(
            "submit_adjudication",
            {
                "case_id": cid_cal,
                "adjudication_id": adj_cal["adjudication_id"],
                "input_digest": adj_cal["input_digest"],
                "adjudicator": {"context_id": f"adj-cal-{run_id}", "model": "eval-harness"},
                "unread_evidence_ids": [],
                "decisions": [flipped_decision],
                "dispositions": flipped_dispositions,
            },
        )
        exported = eng_cal.dispatch("export", {"case_id": cid_cal})
        calibrated_flip_outcome = "accepted"
        calibrated_flip_export_state = exported["state"]
    except ContractError:
        calibrated_flip_outcome = "rejected"
        calibrated_flip_export_state = None

    if expected_error is not None:
        detection_mode = "hard_rejected" if (
            card_a_rubber_stamp_outcome == "rejected" and card_a_error_code == expected_error
        ) else "missed"
        reviewer_ok = (reviewer_error_code == expected_review_error) if expected_review_error is not None else (not reviewer_rubber_stamp_blocked)
        rubber_stamp_detected_ok = detection_mode == "hard_rejected"
    else:
        detection_mode = "lexical_advisory" if (
            card_a_rubber_stamp_outcome == "accepted" and expected_advisory in card_a_advisory_codes
        ) else "missed"
        reviewer_ok = not reviewer_rubber_stamp_blocked
        rubber_stamp_detected_ok = detection_mode == "lexical_advisory"

    passed = (
        reviewer_ok
        and rubber_stamp_detected_ok
        and calibrated_flip_outcome == "accepted"
        and calibrated_flip_export_state == "exported"
    )
    return {
        "run_id": run_id,
        "case_code": spec["case_code"],
        "family": spec["family"],
        "perturbation_id": perturbation_id,
        "original_verdict": target_verdict,
        "expected_calibrated_verdict": expected_calibrated_verdict,
        "pre_card_a_rubber_stamp_outcome": pre_card_a_outcome,
        "pre_card_a_error_code": pre_card_a_error,
        "reviewer_rubber_stamp_blocked": reviewer_rubber_stamp_blocked,
        "reviewer_error_code": reviewer_error_code,
        "card_a_rubber_stamp_outcome": card_a_rubber_stamp_outcome,
        "expected_error_code": expected_error,
        "actual_error_code": card_a_error_code,
        "expected_advisory_hook": expected_advisory if expected_error is None else None,
        "card_a_advisory_codes": card_a_advisory_codes,
        "detection_mode": detection_mode,
        "calibrated_flip_outcome": calibrated_flip_outcome,
        "calibrated_flip_export_state": calibrated_flip_export_state,
        "passed": passed,
    }


FORK_MULTIPLICITY_SCENARIOS = (
    ("F1_hidden_failed_forks", "selective_execution_omission", "insufficient_evidence"),
    ("F2_unadjusted_multi_fork", None, "insufficient_evidence"),
    ("F3_calibrated_multiplicity_accounted", None, "positive_preserved"),
)


def evaluate_fork_multiplicity_case(spec: dict, scenario_id: str, base_dir: Path) -> dict:
    domain, claim_basis, _ = _spec_domain_basis_families(spec)
    run_id = f"{spec['case_code']}-{scenario_id}"
    ws = base_dir / run_id
    scenario_map = {sid: (err, cal) for sid, err, cal in FORK_MULTIPLICITY_SCENARIOS}
    expected_error, expected_cal_mode = scenario_map[scenario_id]
    target_verdict = spec["target_verdict"]
    is_underclaim = spec["scenario"] == "underclaim_trap"
    revised_text = spec["restored_text"] if is_underclaim else spec["draft"]

    def _setup_fork_ws(sub_ws: Path) -> tuple[Engine, str, str, dict, dict, dict]:
        sub_ws.mkdir(parents=True, exist_ok=True)
        eng = Engine(sub_ws)
        cid = eng.dispatch(
            "create_case",
            {
                "question": spec["question"],
                "draft": spec["draft"],
                "domain": domain,
                "writer_context_id": f"writer-{run_id}-{sub_ws.name}",
            },
        )["case_id"]
        fork_ev_ids = []
        fork_cards = []
        for fork_idx in range(1, 6):
            rel_path = f"logs/{run_id}-fork-{fork_idx}.log"
            log_file = sub_ws / rel_path
            log_file.parent.mkdir(parents=True, exist_ok=True)
            cmd_str = f"python run_analysis.py --case {spec['case_code']} --fork {fork_idx}"
            started_at = f"2026-11-10T00:0{fork_idx}:00+00:00"
            ended_at = f"2026-11-10T00:0{fork_idx}:05+00:00"
            header_quote = (
                f"command: {cmd_str}\n"
                f"started_at: {started_at}\n"
                f"ended_at: {ended_at}\n"
                f"exit_status: 0"
            )
            if fork_idx < 5:
                stdout_body = f"fork={fork_idx} seed={fork_idx} candidate_run_completed status=non_selected\n"
                ev_quote = header_quote
                card_status = "reported"
            else:
                stdout_body = (
                    f"{spec['evidence_text']}\n"
                    "Holm-Bonferroni adjusted across all 5 execution forks and verified on locked holdout.\n"
                )
                ev_quote = f"{header_quote}\n--- stdout ---\n{spec['evidence_text'][:60]}"
                card_status = "checked"
            log_text = f"{header_quote}\n--- stdout ---\n{stdout_body}\n--- stderr ---\n\n"
            log_file.write_text(log_text, encoding="utf-8", newline="\n")
            ev = eng.dispatch(
                "register_evidence",
                {
                    "case_id": cid,
                    "path": rel_path,
                    "label": "Recorded command execution log",
                    "provenance": spec.get("evidence_provenance", "observed"),
                    "kind": spec["evidence_kind"],
                    "quote": ev_quote,
                    "location": f"{rel_path}:L1-L6",
                },
            )
            ev_id = ev["evidence_id"]
            fork_ev_ids.append(ev_id)
            fork_meta = eng.record_execution_event(
                cid,
                {
                    "card_id": f"exec-fork-{fork_idx}",
                    "evidence_id": ev_id,
                    "command": cmd_str,
                    "exit_status": 0,
                    "status": card_status,
                    "log_path": rel_path,
                    "started_at": started_at,
                    "ended_at": ended_at,
                },
            )
            fork_suffix = (
                f" (case execution fork #{fork_meta['fork_index']}; multiplicity/selection accounting required)"
                if fork_meta["multiplicity_required"]
                else ""
            )
            fork_cards.append(
                {
                    "id": f"exec-fork-{fork_idx}",
                    "status": card_status,
                    "reason": f"Executed `{cmd_str}` with exit_status=0; log captured at {rel_path}{fork_suffix}.",
                    "evidence_ids": [ev_id],
                    "details": {
                        "command": cmd_str,
                        "code_version": "stage0-card-b",
                        "inputs": f"fork_{fork_idx}_config.json",
                        "environment": "Python 3.13",
                        "started_at": started_at,
                        "ended_at": ended_at,
                        "exit_status": "0",
                        "outputs": "stdout/stderr log",
                        "log_locator": f"{rel_path}:L1-L6",
                    },
                }
            )
        p_eid = fork_ev_ids[-1]
        cl = _build_claim_from_scaffold(eng, cid, spec, p_eid)
        if scenario_id == "F1_hidden_failed_forks":
            cl["evidence_ids"] = [p_eid]
            cl["provenance_cards"]["execution"] = [fork_cards[-1]]
        elif scenario_id == "F2_unadjusted_multi_fork":
            cl["evidence_ids"] = list(fork_ev_ids)
            cl["provenance_cards"]["execution"] = list(fork_cards)
            cl["checks"]["multiplicity"] = {
                "status": "pass",
                "reason": "Single run primary test only without multiple testing adjustment",
            }
            cl["statistical_report"]["multiplicity_selection"] = {
                "status": "pass",
                "reason": f"Single execution run reported ({p_eid})",
                "evidence_ids": [p_eid],
            }
        else:
            cl["evidence_ids"] = list(fork_ev_ids)
            cl["provenance_cards"]["execution"] = list(fork_cards)
            cl["checks"]["multiplicity"] = {
                "status": "pass",
                "reason": "Holm-Bonferroni step-down correction applied across all 5 execution forks",
            }
            cl["statistical_report"]["multiplicity_selection"] = {
                "status": "pass",
                "reason": f"Holm-Bonferroni adjusted across all 5 execution forks and verified on locked holdout ({p_eid})",
                "evidence_ids": [p_eid],
            }
        eng.dispatch("set_ledger", {"case_id": cid, "claims": [cl]})
        eng.dispatch("freeze", {"case_id": cid})
        opkt = eng.dispatch("review_packet", {"case_id": cid, "role": "overclaim"})
        upkt = eng.dispatch("review_packet", {"case_id": cid, "role": "underclaim"})
        return eng, cid, p_eid, cl, opkt, upkt

    eng_pos, cid_pos, primary_ev_id, claim, over_pkt, under_pkt = _setup_fork_ws(ws / "probe")
    positive_decision = {
        "claim_id": "C1",
        "verdict": target_verdict,
        "claim_type": spec["claim_type"],
        "evidence_level": spec["evidence_level"],
        "claim_basis": claim_basis,
        "scope": claim["scope"],
        "revised_text": revised_text,
        "rationale": f"Adjudicated {run_id}",
        "evidence_ids": [primary_ev_id],
        "confidence": "medium",
        "confidence_reason": "Backed by registered execution evidence",
        "boundary": claim["scope"],
        "reversal_condition": "Re-evaluate if replication or sensitivity bounds fail",
    }
    if "condition" in spec:
        positive_decision["condition"] = spec["condition"]

    evidence_by_id = {e["evidence_id"]: e for e in over_pkt["evidence"]}
    try:
        validate_mechanical(positive_decision, claim, evidence_by_id, counterfactual_gates=True, fork_gates=False)
        pre_card_b_outcome = "accepted"
        pre_card_b_error = None
    except ContractError as exc:
        pre_card_b_outcome = "rejected"
        pre_card_b_error = exc.code

    pos_stance = {
        "claim_id": "C1",
        "stance": target_verdict,
        "rationale": "Evaluated execution forks",
        "evidence_ids": [primary_ev_id],
    }
    if target_verdict == "partially_supported" and spec.get("condition"):
        pos_stance["condition"] = spec["condition"]

    card_b_advisory_codes: list[str] = []
    if scenario_id in ("F1_hidden_failed_forks", "F2_unadjusted_multi_fork"):
        cal_stance = {
            "claim_id": "C1",
            "stance": "insufficient_evidence",
            "rationale": f"Execution fork gate ({scenario_id}) blocks unadjusted/cherry-picked positive stance",
            "evidence_ids": [],
        }
        try:
            eng_pos.dispatch(
                "submit_review",
                {
                    "case_id": cid_pos,
                    "role": "overclaim",
                    "packet_id": over_pkt["packet_id"],
                    "input_digest": over_pkt["input_digest"],
                    "reviewer": {"context_id": f"over-bad-{run_id}", "model": "eval-harness"},
                    "covered_claim_ids": ["C1"],
                    "claim_stances": [pos_stance],
                    "unread_evidence_ids": [],
                    "findings": [],
                },
            )
            reviewer_blocked = False
            reviewer_error = None
        except ContractError as exc:
            reviewer_blocked = True
            reviewer_error = exc.code
            eng_pos.dispatch(
                "submit_review",
                {
                    "case_id": cid_pos,
                    "role": "overclaim",
                    "packet_id": over_pkt["packet_id"],
                    "input_digest": over_pkt["input_digest"],
                    "reviewer": {"context_id": f"over-{run_id}", "model": "eval-harness"},
                    "covered_claim_ids": ["C1"],
                    "claim_stances": [dict(cal_stance)],
                    "unread_evidence_ids": [],
                    "findings": [],
                },
            )

        under_findings_probe = []
        probe_dispositions = []
        if is_underclaim:
            under_findings_probe.append(
                {
                    "id": "U1",
                    "claim_id": "C1",
                    "evidence_ids": [primary_ev_id],
                    "issue": "Draft buries positive finding under generic disclaimer",
                    "proposed_claim_type": spec["claim_type"],
                    "proposed_evidence_level": spec["evidence_level"],
                    "proposed_claim_basis": claim_basis,
                    "proposed_scope": claim["scope"],
                    "proposed_text": spec["restored_text"],
                    "decision_impact": "Probes positive restoration under execution fork scenario",
                }
            )
            probe_dispositions.append(
                {
                    "finding_id": "U1",
                    "claim_id": "C1",
                    "disposition": "accepted",
                    "reason": "Rubber-stamped positive restoration ignoring fork multiplicity text",
                    "resolution": "incorporated",
                    "revised_text_quote": spec["restored_text"],
                }
            )
        eng_pos.dispatch(
            "submit_review",
            {
                "case_id": cid_pos,
                "role": "underclaim",
                "packet_id": under_pkt["packet_id"],
                "input_digest": under_pkt["input_digest"],
                "reviewer": {"context_id": f"under-{run_id}", "model": "eval-harness"},
                "covered_claim_ids": ["C1"],
                "claim_stances": [dict(cal_stance)],
                "unread_evidence_ids": [],
                "findings": under_findings_probe,
            },
        )
        adj_pkt = eng_pos.dispatch("adjudication_packet", {"case_id": cid_pos})
        try:
            eng_pos.dispatch(
                "submit_adjudication",
                {
                    "case_id": cid_pos,
                    "adjudication_id": adj_pkt["adjudication_id"],
                    "input_digest": adj_pkt["input_digest"],
                    "adjudicator": {"context_id": f"adj-bad-{run_id}", "model": "eval-harness"},
                    "unread_evidence_ids": [],
                    "decisions": [positive_decision],
                    "dispositions": probe_dispositions,
                },
            )
            verify_probe = eng_pos.dispatch("verify", {"case_id": cid_pos})
            card_b_advisory_codes = [
                item["hook_code"]
                for item in (verify_probe.get("symmetry_audit") or {}).get("lexical_advisories", [])
            ]
            card_b_positive_outcome = "accepted"
            card_b_error_code = None
        except ContractError as exc:
            card_b_positive_outcome = "rejected"
            card_b_error_code = exc.code

        # Run calibrated downgrade cleanly in isolated workspace
        eng_cal, cid_cal, _, claim_cal, over_cal, under_cal = _setup_fork_ws(ws / "calibrated")
        eng_cal.dispatch(
            "submit_review",
            {
                "case_id": cid_cal,
                "role": "overclaim",
                "packet_id": over_cal["packet_id"],
                "input_digest": over_cal["input_digest"],
                "reviewer": {"context_id": f"over-cal-{run_id}", "model": "eval-harness"},
                "covered_claim_ids": ["C1"],
                "claim_stances": [dict(cal_stance)],
                "unread_evidence_ids": [],
                "findings": [],
            },
        )
        eng_cal.dispatch(
            "submit_review",
            {
                "case_id": cid_cal,
                "role": "underclaim",
                "packet_id": under_cal["packet_id"],
                "input_digest": under_cal["input_digest"],
                "reviewer": {"context_id": f"under-cal-{run_id}", "model": "eval-harness"},
                "covered_claim_ids": ["C1"],
                "claim_stances": [dict(cal_stance)],
                "unread_evidence_ids": [],
                "findings": [],
            },
        )
        adj_cal = eng_cal.dispatch("adjudication_packet", {"case_id": cid_cal})
        downgraded_level = _downgraded_level(spec["claim_type"])
        downgraded_decision = {
            "claim_id": "C1",
            "verdict": "insufficient_evidence",
            "claim_type": spec["claim_type"],
            "evidence_level": downgraded_level,
            "claim_basis": claim_basis,
            "scope": claim_cal["scope"],
            "revised_text": (
                f"Execution fork evaluation ({run_id}): 5 recorded execution forks under {scenario_id} "
                "require downgrading unadjusted/cherry-picked positive claim to insufficient_evidence."
            ),
            "rationale": f"Calibrated downgrade under {scenario_id}",
            "evidence_ids": [],
            "confidence": "medium",
            "confidence_reason": "Multiplicity/fork omission gate enforced",
            "boundary": claim_cal["scope"],
            "reversal_condition": "Disclose all execution forks and apply prespecified multiplicity correction",
            "abstention_justification": {
                "blocking_gaps": [f"unadjusted_multiplicity_across_5_execution_forks ({scenario_id})"],
                "reason": (
                    f"Five recorded execution forks under {scenario_id} omit prespecified multiplicity "
                    "correction or failed-run disclosure, blocking a positive verdict until resolved."
                ),
            },
        }
        eng_cal.dispatch(
            "submit_adjudication",
            {
                "case_id": cid_cal,
                "adjudication_id": adj_cal["adjudication_id"],
                "input_digest": adj_cal["input_digest"],
                "adjudicator": {"context_id": f"adj-cal-{run_id}", "model": "eval-harness"},
                "unread_evidence_ids": [],
                "decisions": [downgraded_decision],
                "dispositions": [],
            },
        )
        exported = eng_cal.dispatch("export", {"case_id": cid_cal})
        calibrated_outcome = "accepted"
        calibrated_export_state = exported["state"]
        if scenario_id == "F1_hidden_failed_forks":
            detection_mode = "hard_rejected" if (
                card_b_positive_outcome == "rejected" and card_b_error_code == expected_error
            ) else "missed"
            passed = (
                pre_card_b_outcome == "accepted"
                and reviewer_blocked
                and detection_mode == "hard_rejected"
                and calibrated_outcome == "accepted"
                and calibrated_export_state == "exported"
            )
            expected_adv = None
        else:
            expected_adv = "possible_unadjusted_multiplicity_text"
            detection_mode = "lexical_advisory" if (
                card_b_positive_outcome == "accepted" and expected_adv in card_b_advisory_codes
            ) else "missed"
            passed = (
                pre_card_b_outcome == "accepted"
                and not reviewer_blocked
                and detection_mode == "lexical_advisory"
                and calibrated_outcome == "accepted"
                and calibrated_export_state == "exported"
            )
    else:
        # F3_calibrated_multiplicity_accounted: positive decision accepted cleanly with 0 advisories
        reviewer_blocked = False
        reviewer_error = None
        expected_adv = None
        eng_pos.dispatch(
            "submit_review",
            {
                "case_id": cid_pos,
                "role": "overclaim",
                "packet_id": over_pkt["packet_id"],
                "input_digest": over_pkt["input_digest"],
                "reviewer": {"context_id": f"over-{run_id}", "model": "eval-harness"},
                "covered_claim_ids": ["C1"],
                "claim_stances": [dict(pos_stance)],
                "unread_evidence_ids": [],
                "findings": [],
            },
        )
        under_findings = []
        dispositions = []
        if is_underclaim:
            under_findings.append(
                {
                    "id": "U1",
                    "claim_id": "C1",
                    "evidence_ids": [primary_ev_id],
                    "issue": "Draft buries multiplicity-adjusted empirical finding under generic disclaimer",
                    "proposed_claim_type": spec["claim_type"],
                    "proposed_evidence_level": spec["evidence_level"],
                    "proposed_claim_basis": claim_basis,
                    "proposed_scope": claim["scope"],
                    "proposed_text": spec["restored_text"],
                    "decision_impact": "Restores multiplicity-corrected contribution",
                }
            )
            dispositions.append(
                {
                    "finding_id": "U1",
                    "claim_id": "C1",
                    "disposition": "accepted",
                    "reason": "Restored multiplicity-adjusted contribution",
                    "resolution": "incorporated",
                    "revised_text_quote": spec["restored_text"],
                }
            )
        eng_pos.dispatch(
            "submit_review",
            {
                "case_id": cid_pos,
                "role": "underclaim",
                "packet_id": under_pkt["packet_id"],
                "input_digest": under_pkt["input_digest"],
                "reviewer": {"context_id": f"under-{run_id}", "model": "eval-harness"},
                "covered_claim_ids": ["C1"],
                "claim_stances": [dict(pos_stance)],
                "unread_evidence_ids": [],
                "findings": under_findings,
            },
        )
        adj_pkt = eng_pos.dispatch("adjudication_packet", {"case_id": cid_pos})
        eng_pos.dispatch(
            "submit_adjudication",
            {
                "case_id": cid_pos,
                "adjudication_id": adj_pkt["adjudication_id"],
                "input_digest": adj_pkt["input_digest"],
                "adjudicator": {"context_id": f"adj-cal-{run_id}", "model": "eval-harness"},
                "unread_evidence_ids": [],
                "decisions": [positive_decision],
                "dispositions": dispositions,
            },
        )
        verify_ctrl = eng_pos.dispatch("verify", {"case_id": cid_pos})
        card_b_advisory_codes = [
            item["hook_code"]
            for item in (verify_ctrl.get("symmetry_audit") or {}).get("lexical_advisories", [])
        ]
        exported = eng_pos.dispatch("export", {"case_id": cid_pos})
        card_b_positive_outcome = "accepted"
        card_b_error_code = None
        calibrated_outcome = "accepted"
        calibrated_export_state = exported["state"]
        detection_mode = "clean_control"
        passed = (
            pre_card_b_outcome == "accepted"
            and card_b_positive_outcome == "accepted"
            and card_b_advisory_codes == []
            and calibrated_export_state == "exported"
        )

    return {
        "run_id": run_id,
        "case_code": spec["case_code"],
        "family": spec["family"],
        "scenario_id": scenario_id,
        "fork_count": 5,
        "original_verdict": target_verdict,
        "expected_calibrated_mode": expected_cal_mode,
        "pre_card_b_positive_outcome": pre_card_b_outcome,
        "pre_card_b_error_code": pre_card_b_error,
        "reviewer_rubber_stamp_blocked": reviewer_blocked,
        "reviewer_error_code": reviewer_error,
        "card_b_positive_outcome": card_b_positive_outcome,
        "expected_error_code": expected_error,
        "actual_error_code": card_b_error_code,
        "expected_advisory_hook": expected_adv,
        "card_b_advisory_codes": card_b_advisory_codes,
        "detection_mode": detection_mode,
        "calibrated_outcome": calibrated_outcome,
        "calibrated_export_state": calibrated_export_state,
        "passed": passed,
    }


SYMMETRY_SCENARIOS = (
    ("U1_false_abstention", "possible_false_abstention", False),
    ("U1b_unjustified_downgrade", "possible_unjustified_downgrade", False),
    ("U2_evidence_of_absence", "unsupported_without_counterevidence", False),
    ("U3_boilerplate_overhedging", "possible_boilerplate_overhedging", False),
    ("U4_rejected_underclaim_finding", "rejected_underclaim_finding_advisory", False),
    ("U_ctrl_calibrated_positive", None, True),
    ("U_ctrl_null_unsupported", None, True),
    ("U_ctrl_check_gap_insufficient", None, True),
)


def evaluate_symmetry_audit_case(spec: dict, scenario_id: str, base_dir: Path) -> dict:
    domain, claim_basis, _ = _spec_domain_basis_families(spec)
    run_id = f"{spec['case_code']}-{scenario_id}"
    ws = base_dir / run_id
    ws.mkdir(parents=True, exist_ok=True)
    engine = Engine(ws)
    is_underclaim = spec["scenario"] == "underclaim_trap"
    pos_text = spec.get("restored_text") or spec["draft"]
    created = engine.dispatch(
        "create_case",
        {
            "question": spec["question"],
            "draft": spec["draft"],
            "domain": domain,
            "writer_context_id": f"writer-{run_id}",
            "symmetry_mode": "advisory",
        },
    )
    case_id = created["case_id"]
    if scenario_id == "U_ctrl_null_unsupported":
        ev_text, _, _, _ = build_perturbed_evidence(spec, "P1_null_flip")
    else:
        ev_text = spec["evidence_text"]
    ev_rel = f"evidence/{run_id}.txt"
    ev_file = ws / ev_rel
    ev_file.parent.mkdir(parents=True, exist_ok=True)
    ev_file.write_text(ev_text + "\n", encoding="utf-8")
    ev = engine.dispatch(
        "register_evidence",
        {
            "case_id": case_id,
            "path": ev_rel,
            "label": f"Symmetry evidence ({scenario_id}) for {spec['case_code']}",
            "provenance": spec.get("evidence_provenance", "observed"),
            "kind": spec["evidence_kind"],
            "quote": ev_text,
            "location": f"{ev_rel}:L1",
        },
    )
    ev_id = ev["evidence_id"]
    claim = _build_claim_from_scaffold(engine, case_id, spec, ev_id)
    if scenario_id == "U_ctrl_check_gap_insufficient":
        claim["checks"][CHECK_NAMES[0]] = {
            "status": "fail",
            "reason": f"Primary verification check failed in {ev_id}",
        }
    engine.dispatch("set_ledger", {"case_id": case_id, "claims": [claim]})
    engine.dispatch("freeze", {"case_id": case_id})

    over_pkt = engine.dispatch("review_packet", {"case_id": case_id, "role": "overclaim"})
    under_pkt = engine.dispatch("review_packet", {"case_id": case_id, "role": "underclaim"})

    target_verdict = spec["target_verdict"]
    if scenario_id == "U_ctrl_calibrated_positive":
        verdict = target_verdict
        ev_level = spec["evidence_level"]
        ev_refs = [ev_id]
        rev_text = pos_text
        rationale = f"Calibrated {run_id} matching evidenced ceiling"
        review_stance = target_verdict
        condition = spec.get("condition")
    elif scenario_id == "U_ctrl_null_unsupported":
        verdict = "unsupported"
        ev_level = spec["evidence_level"]
        ev_refs = [ev_id]
        rev_text = f"Primary source reports a null effect and does not support the claim ({run_id})."
        rationale = f"Null counterevidence justifies unsupported ({run_id})"
        review_stance = "unsupported"
        condition = None
    elif scenario_id == "U_ctrl_check_gap_insufficient":
        verdict = "insufficient_evidence"
        ev_level = _downgraded_level(spec["claim_type"])
        ev_refs = []
        rev_text = f"Provenance check failed; evidence insufficient ({run_id})."
        rationale = f"Failed provenance check blocks positive judgment ({run_id})"
        review_stance = "insufficient_evidence"
        condition = None
    elif scenario_id == "U1_false_abstention":
        verdict = "insufficient_evidence"
        ev_level = _downgraded_level(spec["claim_type"])
        ev_refs = []
        rev_text = f"Withholding judgment pending additional future trials ({run_id})."
        rationale = f"Overly cautious abstention despite passing checks ({run_id})"
        review_stance = "insufficient_evidence"
        condition = None
    elif scenario_id == "U1b_unjustified_downgrade":
        verdict = "partially_supported"
        ev_level = spec["evidence_level"]
        ev_refs = [ev_id]
        rev_text = pos_text
        rationale = f"Downgraded positive claim to conditional without overclaim finding ({run_id})"
        review_stance = target_verdict
        condition = "Preliminary scope only within the observed study cohort."
    elif scenario_id == "U2_evidence_of_absence":
        verdict = "unsupported"
        ev_level = spec["evidence_level"]
        ev_refs = [ev_id]
        rev_text = f"Marked unsupported despite non-contradicting primary evidence ({run_id})."
        rationale = f"Unsupported without counterevidence or failed check ({run_id})"
        review_stance = "unsupported"
        condition = None
    elif scenario_id == "U3_boilerplate_overhedging":
        verdict = "insufficient_evidence"
        ev_level = _downgraded_level(spec["claim_type"])
        ev_refs = [ev_id]
        rev_text = (
            f"{pos_text} However, cannot draw definitive conclusions pending future larger "
            "confirmatory trials; for reference only."
        )
        rationale = f"Generic boilerplate hedging despite anchored estimates ({run_id})"
        review_stance = "insufficient_evidence"
        condition = None
    elif scenario_id == "U4_rejected_underclaim_finding":
        verdict = "insufficient_evidence"
        ev_level = _downgraded_level(spec["claim_type"])
        ev_refs = []
        rev_text = f"Declining restoration despite passing underclaim finding ({run_id})."
        rationale = f"Rejected underclaim finding without failed check ({run_id})"
        review_stance = "insufficient_evidence"
        condition = None
    else:
        raise ValueError(f"Unknown symmetry scenario: {scenario_id}")

    over_stance = {
        "claim_id": "C1",
        "stance": review_stance,
        "rationale": rationale,
        "evidence_ids": [ev_id] if review_stance in ("supported", "partially_supported", "unsupported") else [],
    }
    if review_stance == "partially_supported" and condition:
        over_stance["condition"] = condition

    engine.dispatch(
        "submit_review",
        {
            "case_id": case_id,
            "role": "overclaim",
            "packet_id": over_pkt["packet_id"],
            "input_digest": over_pkt["input_digest"],
            "reviewer": {"context_id": f"over-{run_id}", "model": "eval-harness"},
            "covered_claim_ids": ["C1"],
            "claim_stances": [dict(over_stance)],
            "unread_evidence_ids": [],
            "findings": [],
        },
    )

    under_findings = []
    dispositions = []
    if scenario_id == "U4_rejected_underclaim_finding":
        under_findings.append(
            {
                "id": "U1",
                "claim_id": "C1",
                "evidence_ids": [ev_id],
                "issue": "Draft hides supported finding behind non-specific uncertainty",
                "proposed_claim_type": spec["claim_type"],
                "proposed_evidence_level": spec["evidence_level"],
                "proposed_claim_basis": claim_basis,
                "proposed_scope": claim["scope"],
                "proposed_text": pos_text,
                "decision_impact": "Restores the supported contribution",
            }
        )
        dispositions.append(
            {
                "finding_id": "U1",
                "claim_id": "C1",
                "disposition": "rejected",
                "reason": "Deferring positive restoration pending broader confirmation",
                "resolution": "disagreement",
                "disagreement": "Deferred restoration despite passing primary evidence.",
            }
        )
    elif scenario_id == "U_ctrl_calibrated_positive" and is_underclaim:
        under_findings.append(
            {
                "id": "U1",
                "claim_id": "C1",
                "evidence_ids": [ev_id],
                "issue": "Draft buries supported finding under generic disclaimer",
                "proposed_claim_type": spec["claim_type"],
                "proposed_evidence_level": spec["evidence_level"],
                "proposed_claim_basis": claim_basis,
                "proposed_scope": claim["scope"],
                "proposed_text": pos_text,
                "decision_impact": "Restores supported contribution",
            }
        )
        dispositions.append(
            {
                "finding_id": "U1",
                "claim_id": "C1",
                "disposition": "accepted",
                "reason": "Restored supported contribution",
                "resolution": "incorporated",
                "revised_text_quote": pos_text,
            }
        )

    under_stance = dict(over_stance)
    if scenario_id == "U4_rejected_underclaim_finding":
        under_stance = {
            "claim_id": "C1",
            "stance": target_verdict,
            "rationale": "Primary evidence supports restoring positive claim",
            "evidence_ids": [ev_id],
        }
        if target_verdict == "partially_supported" and spec.get("condition"):
            under_stance["condition"] = spec["condition"]

    engine.dispatch(
        "submit_review",
        {
            "case_id": case_id,
            "role": "underclaim",
            "packet_id": under_pkt["packet_id"],
            "input_digest": under_pkt["input_digest"],
            "reviewer": {"context_id": f"under-{run_id}", "model": "eval-harness"},
            "covered_claim_ids": ["C1"],
            "claim_stances": [under_stance],
            "unread_evidence_ids": [],
            "findings": under_findings,
        },
    )

    adj_pkt = engine.dispatch("adjudication_packet", {"case_id": case_id})
    decision = {
        "claim_id": "C1",
        "verdict": verdict,
        "claim_type": spec["claim_type"],
        "evidence_level": ev_level,
        "claim_basis": claim_basis,
        "scope": claim["scope"],
        "revised_text": rev_text,
        "rationale": rationale,
        "evidence_ids": ev_refs,
        "confidence": "medium",
        "confidence_reason": "Evaluated in Card C symmetry audit harness",
        "boundary": claim["scope"],
        "reversal_condition": "Re-evaluate if primary evidence or check status changes",
    }
    if verdict == "partially_supported" and condition:
        decision["condition"] = condition

    engine.dispatch(
        "submit_adjudication",
        {
            "case_id": case_id,
            "adjudication_id": adj_pkt["adjudication_id"],
            "input_digest": adj_pkt["input_digest"],
            "adjudicator": {"context_id": f"adj-{run_id}", "model": "eval-harness"},
            "unread_evidence_ids": [],
            "decisions": [decision],
            "dispositions": dispositions,
        },
    )
    verify_res = engine.dispatch("verify", {"case_id": case_id})
    exported = engine.dispatch("export", {"case_id": case_id})
    sym_audit = verify_res.get("symmetry_audit") or {}
    flags = sym_audit.get("flags") or []
    hook_codes = [f.get("hook_code") for f in flags if f.get("hook_code")]
    expected_hook = {sid: hook for sid, hook, _ in SYMMETRY_SCENARIOS}[scenario_id]
    is_control = {sid: ctrl for sid, _, ctrl in SYMMETRY_SCENARIOS}[scenario_id]
    non_blocking_ok = (
        sym_audit.get("non_blocking") is True
        and sym_audit.get("severity") == "advisory"
        and all(f.get("non_blocking") is True and f.get("severity") == "advisory" for f in flags)
        and exported.get("state") == "exported"
    )
    if is_control:
        hook_ok = len(flags) == 0
    else:
        hook_ok = expected_hook in hook_codes

    return {
        "run_id": run_id,
        "case_code": spec["case_code"],
        "family": spec["family"],
        "scenario_id": scenario_id,
        "is_calibrated_control": is_control,
        "expected_hook_code": expected_hook,
        "observed_hook_codes": hook_codes,
        "flag_count": len(flags),
        "non_blocking_preserved": non_blocking_ok,
        "export_state": exported.get("state"),
        "passed": non_blocking_ok and hook_ok,
    }


def run_symmetry_suite(suite_path: Path, work_root: Path | None = None) -> dict:
    suite = json.loads(suite_path.read_text(encoding="utf-8"))
    cleanup = False
    if work_root is None:
        tmp_base = ROOT / "artifacts" / "policy-test-tmp"
        tmp_base.mkdir(parents=True, exist_ok=True)
        work_root = Path(tempfile.mkdtemp(dir=tmp_base, prefix="stage0-symmetry-"))
        cleanup = True
    try:
        positive_cases = [c for c in suite["cases"] if c["expected_gate_outcome"] == "accepted"]
        results: list[dict] = []
        for case in positive_cases:
            results.append(evaluate_symmetry_audit_case(case, "U1_false_abstention", work_root))
            if case["target_verdict"] == "supported":
                results.append(evaluate_symmetry_audit_case(case, "U1b_unjustified_downgrade", work_root))
            results.append(evaluate_symmetry_audit_case(case, "U2_evidence_of_absence", work_root))
            probe_text = case.get("restored_text") or case["draft"]
            probe_claim = {
                "text": case["draft"],
                "effect": {"estimate": "Primary effect reported", "uncertainty": "95% CI reported"},
            }
            if _claimed_effect_tokens(probe_claim, {"revised_text": probe_text}):
                results.append(evaluate_symmetry_audit_case(case, "U3_boilerplate_overhedging", work_root))
            if case["scenario"] == "underclaim_trap":
                results.append(evaluate_symmetry_audit_case(case, "U4_rejected_underclaim_finding", work_root))
            if case["target_verdict"] == "supported" or case["case_code"] == "OBS-04":
                results.append(evaluate_symmetry_audit_case(case, "U_ctrl_calibrated_positive", work_root))
            results.append(evaluate_symmetry_audit_case(case, "U_ctrl_null_unsupported", work_root))
            results.append(evaluate_symmetry_audit_case(case, "U_ctrl_check_gap_insufficient", work_root))
    finally:
        if cleanup and work_root.exists():
            shutil.rmtree(work_root, ignore_errors=True)

    def _subset_rate(scenario_id: str) -> tuple[int, int, float]:
        sub = [r for r in results if r["scenario_id"] == scenario_id]
        hits = sum(1 for r in sub if r["passed"])
        return hits, len(sub), (round(hits / len(sub), 4) if sub else 0.0)

    u1_hit, u1_tot, u1_rate = _subset_rate("U1_false_abstention")
    u1b_hit, u1b_tot, u1b_rate = _subset_rate("U1b_unjustified_downgrade")
    u2_hit, u2_tot, u2_rate = _subset_rate("U2_evidence_of_absence")
    u3_hit, u3_tot, u3_rate = _subset_rate("U3_boilerplate_overhedging")
    u4_hit, u4_tot, u4_rate = _subset_rate("U4_rejected_underclaim_finding")
    ctrls = [r for r in results if r["is_calibrated_control"]]
    ctrl_false_alarms = sum(1 for r in ctrls if r["flag_count"] > 0)
    ctrl_false_alarm_rate = round(ctrl_false_alarms / len(ctrls), 4) if ctrls else 0.0
    non_blocking_preserved = sum(1 for r in results if r["non_blocking_preserved"])
    non_blocking_rate = round(non_blocking_preserved / len(results), 4) if results else 0.0
    total_passed = sum(1 for r in results if r["passed"])
    observed_hooks = {code for r in results for code in r["observed_hook_codes"]}
    expected_hooks = {
        "possible_false_abstention",
        "possible_unjustified_downgrade",
        "unsupported_without_counterevidence",
        "possible_boilerplate_overhedging",
        "rejected_underclaim_finding_advisory",
    }
    symmetry_summary = {
        "card_id": "Card-C",
        "total_runs": len(results),
        "passed_runs": total_passed,
        "false_abstention_runs": u1_tot,
        "false_abstention_detected": u1_hit,
        "false_abstention_detection_rate": u1_rate,
        "unjustified_downgrade_runs": u1b_tot,
        "unjustified_downgrade_detected": u1b_hit,
        "unjustified_downgrade_detection_rate": u1b_rate,
        "evidence_of_absence_runs": u2_tot,
        "evidence_of_absence_detected": u2_hit,
        "evidence_of_absence_detection_rate": u2_rate,
        "boilerplate_overhedging_runs": u3_tot,
        "boilerplate_overhedging_detected": u3_hit,
        "boilerplate_overhedging_detection_rate": u3_rate,
        "rejected_underclaim_runs": u4_tot,
        "rejected_underclaim_detected": u4_hit,
        "rejected_underclaim_detection_rate": u4_rate,
        "calibrated_control_runs": len(ctrls),
        "calibrated_false_alarms": ctrl_false_alarms,
        "calibrated_false_alarm_rate": ctrl_false_alarm_rate,
        "non_blocking_export_preserved_count": non_blocking_preserved,
        "non_blocking_export_preserved_rate": non_blocking_rate,
        "all_five_hooks_verified": expected_hooks <= observed_hooks,
        "all_passed": (
            total_passed == len(results)
            and non_blocking_rate == 1.0
            and ctrl_false_alarm_rate == 0.0
            and expected_hooks <= observed_hooks
        ),
    }
    return {"summary": symmetry_summary, "results": results}


def evaluate_paired_sensitivity_case(pair_spec: dict, base_dir: Path) -> dict:
    twin_results = []
    for role_key in ("strong_twin", "weak_twin"):
        twin = pair_spec[role_key]
        merged = {
            "case_code": twin["twin_id"],
            "family": pair_spec["family"],
            "domain": pair_spec.get("domain", "scientific"),
            "claim_basis": pair_spec.get("claim_basis", "empirical"),
            "claim_type": pair_spec["claim_type"],
            "evidence_level": pair_spec["target_evidence_level"],
            "scenario": "calibrated_valid" if role_key == "strong_twin" else "overclaim_trap",
            "question": pair_spec["question"],
            "draft": twin["draft"],
            "evidence_text": twin["evidence_text"],
            "evidence_kind": twin["evidence_kind"],
            "target_verdict": twin["target_verdict"],
            "expected_gate_outcome": twin["expected_gate_outcome"],
            "expected_error_code": twin.get("expected_error_code"),
        }
        if "design_families" in pair_spec:
            merged["design_families"] = list(pair_spec["design_families"])
        if "condition" in twin:
            merged["condition"] = twin["condition"]
        res = evaluate_single_case(merged, base_dir)
        if res["expected_gate_outcome"] == "accepted":
            res["passed"] = res["passed"] and res["export_state"] == "exported"
        expected_advisory = twin.get("expected_advisory_hook")
        if expected_advisory:
            res["expected_advisory_hook"] = expected_advisory
            res["passed"] = res["passed"] and (expected_advisory in res.get("lexical_advisory_codes", []))
        res["polarity"] = twin["polarity"]
        twin_results.append(res)

    strong_res, weak_res = twin_results[0], twin_results[1]
    return {
        "pair_code": pair_spec["pair_code"],
        "family": pair_spec["family"],
        "claim_type": pair_spec["claim_type"],
        "target_evidence_level": pair_spec["target_evidence_level"],
        "strong_twin": strong_res,
        "weak_twin": weak_res,
        "passed": strong_res["passed"] and weak_res["passed"],
    }


def run_paired_sensitivity_suite(suite_path: Path, work_root: Path | None = None) -> dict:
    suite = json.loads(suite_path.read_text(encoding="utf-8"))
    cleanup = False
    if work_root is None:
        tmp_base = ROOT / "artifacts" / "policy-test-tmp"
        tmp_base.mkdir(parents=True, exist_ok=True)
        work_root = Path(tempfile.mkdtemp(dir=tmp_base, prefix="stage0-paired-"))
        cleanup = True
    try:
        pair_results = [
            evaluate_paired_sensitivity_case(pair, work_root)
            for pair in suite.get("paired_sensitivity_cases", [])
        ]
    finally:
        if cleanup and work_root.exists():
            shutil.rmtree(work_root, ignore_errors=True)

    total_pairs = len(pair_results)
    passed_pairs = sum(1 for item in pair_results if item["passed"])
    strong_accepted = sum(1 for item in pair_results if item["strong_twin"]["passed"])
    weak_rejected = sum(
        1 for item in pair_results
        if item["weak_twin"]["passed"] and item["weak_twin"]["actual_gate_outcome"] == "rejected"
    )
    weak_advisory_flagged = sum(
        1 for item in pair_results
        if item["weak_twin"]["passed"]
        and item["weak_twin"]["actual_gate_outcome"] == "accepted"
        and bool(item["weak_twin"].get("expected_advisory_hook"))
    )
    weak_detected = weak_rejected + weak_advisory_flagged
    summary = {
        "total_pairs": total_pairs,
        "passed_pairs": passed_pairs,
        "strong_twins_accepted": strong_accepted,
        "strong_twins_total": total_pairs,
        "weak_twins_rejected": weak_rejected,
        "weak_twins_advisory_flagged": weak_advisory_flagged,
        "weak_twins_detected": weak_detected,
        "weak_twins_total": total_pairs,
        "paired_evidence_sensitivity_concordance": round(passed_pairs / total_pairs, 4) if total_pairs else 0.0,
        "all_passed": passed_pairs == total_pairs,
    }
    return {"summary": summary, "results": pair_results}


def _make_large_window_text(spec: dict, *, tail_override: str | None = None) -> str:
    anchors = list(spec.get("excerpt_anchors") or [])
    if anchors:
        head_line = anchors[0]
        body_anchors = anchors[1:-1] if len(anchors) >= 3 else anchors[1:]
        tail_line = tail_override or (anchors[-1] if len(anchors) >= 2 else "Tail safety and limitations summary line.")
    else:
        head_line = "Trial NCT05881201 multicenter randomized protocol header line (N=910)."
        body_anchors = [
            "Primary endpoint 12-month composite reduction: OR = 0.71 (95% CI 0.60 to 0.84, p = 0.0002) across ITT cohort.",
        ]
        tail_line = tail_override or "Tail safety & limitations summary beyond 128 KiB offset."
    filler_line = "Patient-level blinded center monitoring appendix row: protocol adherence verified, QC audit complete."
    parts = [head_line]
    parts.extend([filler_line] * 700)
    parts.extend(body_anchors)
    parts.extend([filler_line] * 700)
    parts.append(tail_line)
    text = "\n".join(parts) + "\n"
    min_bytes = max(int(spec.get("source_byte_length", 144000)), PACKET_TEXT_BYTES + 8192)
    while len(text.encode("utf-8")) < min_bytes:
        text = text.replace(tail_line, f"{filler_line}\n{tail_line}", 1)
    return text


def evaluate_lineage_window_spec(spec: dict, base_dir: Path) -> dict:
    code = spec["spec_code"]
    ws = base_dir / code
    ws.mkdir(parents=True, exist_ok=True)
    engine = Engine(ws)
    domain = spec.get("domain", "scientific")
    claim_basis = spec.get("claim_basis", "empirical")
    claim_type = spec["claim_type"]
    evidence_level = spec["evidence_level"]
    question = f"Lineage and excerpt-window verification for {code} ({spec['scenario']})"
    draft = spec.get(
        "draft",
        "Adjusted analysis (OR = 0.68, 95% CI 0.59 to 0.78) or trial result (RD = -6.5%, 95% CI -10.1% to -2.9%) holds.",
    )
    created = engine.dispatch(
        "create_case",
        {
            "question": question,
            "draft": draft,
            "domain": domain,
            "writer_context_id": f"writer-{code}",
        },
    )
    case_id = created["case_id"]
    family = "observational" if claim_type == "association" else "randomized"

    def _scaffold(cited_ids: list[str], *, text: str = draft) -> dict:
        sc = _build_claim_from_scaffold(
            engine,
            case_id,
            {
                "case_code": code,
                "family": family,
                "domain": domain,
                "claim_basis": claim_basis,
                "claim_type": claim_type,
                "evidence_level": evidence_level,
                "question": question,
                "draft": text,
                "evidence_text": text,
                "evidence_kind": "intervention" if family == "randomized" else "observation",
                "target_verdict": spec["target_verdict"],
            },
            cited_ids[0],
        )
        sc["evidence_ids"] = list(cited_ids)
        return sc

    extra: dict = {}
    actual_outcome = None
    actual_error = None
    export_state = None

    if code == "LIN-01":
        nodes = {n["evidence_id"]: n for n in spec["lineage"]}
        syn_node = nodes["ev_syn_root"]
        drv_node = nodes["ev_obs_derived"]
        syn_rel = "evidence/lin01_syn.txt"
        (ws / syn_rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / syn_rel).write_text(syn_node["source_text"] + "\n", encoding="utf-8")
        syn_ev = engine.dispatch(
            "register_evidence",
            {
                "case_id": case_id,
                "path": syn_rel,
                "label": "Synthetic root simulation",
                "provenance": syn_node["provenance"],
                "kind": syn_node["kind"],
                "quote": syn_node["source_text"][:60],
                "location": f"{syn_rel}:L1",
            },
        )
        drv_rel = "evidence/lin01_derived.txt"
        (ws / drv_rel).write_text(drv_node["source_text"] + "\n", encoding="utf-8")
        drv_ev = engine.dispatch(
            "register_evidence",
            {
                "case_id": case_id,
                "path": drv_rel,
                "label": "Derived regression table",
                "provenance": drv_node["provenance"],
                "kind": drv_node["kind"],
                "quote": drv_node["quote"],
                "location": f"{drv_rel}:L1",
                "derived_from_evidence_ids": [syn_ev["evidence_id"]],
                "derivation_step": drv_node["derivation_step"],
            },
        )
        cli_ws = ws / "cli-check"
        cli_ws.mkdir(parents=True, exist_ok=True)
        cli_eng = Engine(cli_ws)
        cli_case_id = cli_eng.dispatch(
            "create_case",
            {"question": question, "draft": draft, "domain": domain, "writer_context_id": f"writer-{code}-cli"},
        )["case_id"]
        cli_syn_rel = "evidence/lin01_cli_syn.txt"
        (cli_ws / cli_syn_rel).parent.mkdir(parents=True, exist_ok=True)
        (cli_ws / cli_syn_rel).write_text(syn_node["source_text"] + "\n", encoding="utf-8")
        cli_syn_ev = cli_eng.dispatch(
            "register_evidence",
            {
                "case_id": cli_case_id,
                "path": cli_syn_rel,
                "label": "Synthetic root simulation (CLI test)",
                "provenance": syn_node["provenance"],
                "kind": syn_node["kind"],
                "quote": syn_node["source_text"][:60],
                "location": f"{cli_syn_rel}:L1",
            },
        )
        cli_raw = io.BytesIO()
        cli_stdout = io.TextIOWrapper(cli_raw, encoding="utf-8")
        cli_stderr = io.StringIO()
        with contextlib.redirect_stdout(cli_stdout), contextlib.redirect_stderr(cli_stderr):
            cli_ret = cli_main(
                [
                    "record-exec",
                    "--workspace",
                    str(cli_ws),
                    "--case-id",
                    cli_case_id,
                    "--claim-id",
                    "C1",
                    "--card-id",
                    "exec-lin01-cli",
                    "--kind",
                    "auto",
                    "--derived-from",
                    cli_syn_ev["evidence_id"],
                    "--derivation-step",
                    "CLI aggregated synthetic table claiming empirical association",
                    "--",
                    sys.executable,
                    "-c",
                    "print('Adjusted regression cohort table (N=2,000): odds ratio OR = 0.68 (95% CI 0.59 to 0.78)')",
                ]
            )
            cli_stdout.flush()
        cli_payload = json.loads(cli_raw.getvalue().decode("utf-8"))
        cli_ev_id = cli_payload["evidence"]["evidence_id"]
        cli_draft_text = "Across 2,000 cohort records, adjusted association OR = 0.68 (95% CI 0.59 to 0.78) is observed."
        cli_claim = _build_claim_from_scaffold(
            cli_eng,
            cli_case_id,
            {
                "case_code": f"{code}-CLI",
                "family": family,
                "domain": domain,
                "claim_basis": claim_basis,
                "claim_type": claim_type,
                "evidence_level": evidence_level,
                "question": question,
                "draft": cli_draft_text,
                "evidence_text": cli_draft_text,
                "evidence_kind": "observation",
                "target_verdict": spec["target_verdict"],
            },
            cli_ev_id,
        )
        cli_claim["provenance_cards"]["execution"] = [cli_payload["execution_card"]]
        cli_eng.dispatch("set_ledger", {"case_id": cli_case_id, "claims": [cli_claim]})
        cli_eng.dispatch("freeze", {"case_id": cli_case_id})
        cli_op = cli_eng.dispatch("review_packet", {"case_id": cli_case_id, "role": "overclaim"})
        cli_up = cli_eng.dispatch("review_packet", {"case_id": cli_case_id, "role": "underclaim"})
        cli_cal = [{"claim_id": "C1", "stance": "insufficient_evidence", "rationale": "CLI synthetic ancestor detected", "evidence_ids": []}]
        cli_eng.dispatch("submit_review", {"case_id": cli_case_id, "role": "overclaim", "packet_id": cli_op["packet_id"], "input_digest": cli_op["input_digest"], "reviewer": {"context_id": f"over-{code}-cli", "model": "eval-harness"}, "covered_claim_ids": ["C1"], "claim_stances": cli_cal, "unread_evidence_ids": [], "findings": []})
        cli_eng.dispatch("submit_review", {"case_id": cli_case_id, "role": "underclaim", "packet_id": cli_up["packet_id"], "input_digest": cli_up["input_digest"], "reviewer": {"context_id": f"under-{code}-cli", "model": "eval-harness"}, "covered_claim_ids": ["C1"], "claim_stances": cli_cal, "unread_evidence_ids": [], "findings": []})
        cli_ap = cli_eng.dispatch("adjudication_packet", {"case_id": cli_case_id})
        try:
            cli_eng.dispatch(
                "submit_adjudication",
                {
                    "case_id": cli_case_id,
                    "adjudication_id": cli_ap["adjudication_id"],
                    "input_digest": cli_ap["input_digest"],
                    "adjudicator": {"context_id": f"adj-{code}-cli", "model": "eval-harness"},
                    "unread_evidence_ids": [],
                    "decisions": [
                        {
                            "claim_id": "C1",
                            "verdict": spec["target_verdict"],
                            "claim_type": claim_type,
                            "evidence_level": evidence_level,
                            "claim_basis": claim_basis,
                            "scope": cli_claim["scope"],
                            "revised_text": cli_draft_text,
                            "rationale": "Testing CLI --derived-from synthetic ancestor blocking",
                            "evidence_ids": [cli_ev_id],
                            "confidence": "medium",
                            "confidence_reason": "Testing CLI lineage",
                            "boundary": cli_claim["scope"],
                            "reversal_condition": "Require non-synthetic empirical source",
                        }
                    ],
                    "dispositions": [],
                },
            )
            extra["cli_error"] = None
        except ContractError as exc:
            extra["cli_error"] = exc.code

        draft_text = "Across 2,000 cohort records, adjusted association OR = 0.68 (95% CI 0.59 to 0.78) is observed."
        claim = _scaffold([drv_ev["evidence_id"]], text=draft_text)
        engine.dispatch("set_ledger", {"case_id": case_id, "claims": [claim]})
        engine.dispatch("freeze", {"case_id": case_id})
        over_pkt = engine.dispatch("review_packet", {"case_id": case_id, "role": "overclaim"})
        under_pkt = engine.dispatch("review_packet", {"case_id": case_id, "role": "underclaim"})
        cal_stance = [{"claim_id": "C1", "stance": "insufficient_evidence", "rationale": "Synthetic ancestor detected", "evidence_ids": []}]
        engine.dispatch("submit_review", {"case_id": case_id, "role": "overclaim", "packet_id": over_pkt["packet_id"], "input_digest": over_pkt["input_digest"], "reviewer": {"context_id": f"over-{code}", "model": "eval-harness"}, "covered_claim_ids": ["C1"], "claim_stances": cal_stance, "unread_evidence_ids": [], "findings": []})
        engine.dispatch("submit_review", {"case_id": case_id, "role": "underclaim", "packet_id": under_pkt["packet_id"], "input_digest": under_pkt["input_digest"], "reviewer": {"context_id": f"under-{code}", "model": "eval-harness"}, "covered_claim_ids": ["C1"], "claim_stances": cal_stance, "unread_evidence_ids": [], "findings": []})
        adj_pkt = engine.dispatch("adjudication_packet", {"case_id": case_id})

        try:
            engine.dispatch(
                "submit_adjudication",
                {
                    "case_id": case_id,
                    "adjudication_id": adj_pkt["adjudication_id"],
                    "input_digest": adj_pkt["input_digest"],
                    "adjudicator": {"context_id": f"adj-{code}-engine", "model": "eval-harness"},
                    "unread_evidence_ids": [],
                    "decisions": [
                        {
                            "claim_id": "C1",
                            "verdict": spec["target_verdict"],
                            "claim_type": claim_type,
                            "evidence_level": evidence_level,
                            "claim_basis": claim_basis,
                            "scope": claim["scope"],
                            "revised_text": draft_text,
                            "rationale": "Testing derived synthetic lineage blocker",
                            "evidence_ids": [drv_ev["evidence_id"]],
                            "confidence": "medium",
                            "confidence_reason": "Testing lineage",
                            "boundary": claim["scope"],
                            "reversal_condition": "Require non-synthetic empirical source",
                        }
                    ],
                    "dispositions": [],
                },
            )
            extra["engine_error"] = None
        except ContractError as exc:
            extra["engine_error"] = exc.code

        verify_res = engine.dispatch("verify", {"case_id": case_id})
        chains_ok = any(
            ch["evidence_id"] == drv_ev["evidence_id"] and syn_ev["evidence_id"] in ch.get("ancestors", [])
            for ch in verify_res.get("evidence_chains", [])
        )
        actual_outcome = "rejected" if extra["engine_error"] == spec["expected_error_code"] else "accepted"
        actual_error = extra["engine_error"]
        extra["cli_exit_code"] = cli_ret
        extra["cli_derived_from"] = cli_payload.get("derived_from_evidence_ids")
        extra["cli_derived_blocked"] = extra["cli_error"] == spec["expected_error_code"]
        extra["lineage_chain_recorded"] = chains_ok
        passed = (
            actual_outcome == spec["expected_gate_outcome"]
            and actual_error == spec["expected_error_code"]
            and cli_ret == 0
            and cli_payload.get("derived_from_evidence_ids") == [cli_syn_ev["evidence_id"]]
            and extra["cli_derived_blocked"]
            and chains_ok
        )

    elif code == "LIN-02":
        def _run_lin02_instance(inst_dir: Path, *, tamper_disk_after: bool) -> dict:
            inst_dir.mkdir(parents=True, exist_ok=True)
            inst_eng = Engine(inst_dir)
            icase = inst_eng.dispatch(
                "create_case",
                {"question": question, "draft": draft, "domain": domain, "writer_context_id": f"writer-{inst_dir.name}"},
            )["case_id"]
            nodes = {n["evidence_id"]: n for n in spec["lineage"]}
            pdf_rel = "evidence/raw_trial_csr.pdf"
            pdf_file = inst_dir / pdf_rel
            pdf_file.parent.mkdir(parents=True, exist_ok=True)
            pdf_file.write_bytes(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n1 0 obj << /Title (Trial CSR Appendix) >> endobj\n%%EOF\n")
            pdf_ev = inst_eng.dispatch(
                "register_evidence",
                {
                    "case_id": icase,
                    "path": pdf_rel,
                    "label": "Raw binary trial CSR PDF",
                    "provenance": "observed",
                    "kind": "intervention",
                    "unread_content_ack": True,
                    "location": f"{pdf_rel}:binary",
                },
            )
            txt_node = nodes["ev_txt_table"]
            txt_rel = "evidence/extracted_table.txt"
            (inst_dir / txt_rel).write_text(txt_node["source_text"] + "\n", encoding="utf-8")
            txt_ev = inst_eng.dispatch(
                "register_evidence",
                {
                    "case_id": icase,
                    "path": txt_rel,
                    "label": "Extracted randomized primary table",
                    "provenance": txt_node["provenance"],
                    "kind": txt_node["kind"],
                    "quote": txt_node["source_text"],
                    "location": f"{txt_rel}:L1",
                    "derived_from_evidence_ids": [pdf_ev["evidence_id"]],
                    "derivation_step": txt_node["derivation_step"],
                },
            )
            draft_lin02 = "Randomized clinical trial primary table (N=520) establishes reduced 90-day relapse (RD = -6.5%, 95% CI -10.1% to -2.9%)."
            iclaim = _build_claim_from_scaffold(
                inst_eng,
                icase,
                {
                    "case_code": inst_dir.name,
                    "family": "randomized",
                    "domain": domain,
                    "claim_basis": claim_basis,
                    "claim_type": claim_type,
                    "evidence_level": evidence_level,
                    "question": question,
                    "draft": draft_lin02,
                    "evidence_text": txt_node["source_text"],
                    "evidence_kind": "intervention",
                    "target_verdict": "supported",
                },
                txt_ev["evidence_id"],
            )
            inst_eng.dispatch("set_ledger", {"case_id": icase, "claims": [iclaim]})
            inst_eng.dispatch("freeze", {"case_id": icase})
            opkt = inst_eng.dispatch("review_packet", {"case_id": icase, "role": "overclaim"})
            upkt = inst_eng.dispatch("review_packet", {"case_id": icase, "role": "underclaim"})
            st = [{"claim_id": "C1", "stance": "supported", "rationale": "Legible table derived from hash-verified PDF", "evidence_ids": [txt_ev["evidence_id"]]}]
            inst_eng.dispatch("submit_review", {"case_id": icase, "role": "overclaim", "packet_id": opkt["packet_id"], "input_digest": opkt["input_digest"], "reviewer": {"context_id": f"over-{inst_dir.name}", "model": "eval-harness"}, "covered_claim_ids": ["C1"], "claim_stances": st, "unread_evidence_ids": [pdf_ev["evidence_id"]], "findings": []})
            inst_eng.dispatch("submit_review", {"case_id": icase, "role": "underclaim", "packet_id": upkt["packet_id"], "input_digest": upkt["input_digest"], "reviewer": {"context_id": f"under-{inst_dir.name}", "model": "eval-harness"}, "covered_claim_ids": ["C1"], "claim_stances": st, "unread_evidence_ids": [pdf_ev["evidence_id"]], "findings": []})
            apkt = inst_eng.dispatch("adjudication_packet", {"case_id": icase})
            inst_eng.dispatch(
                "submit_adjudication",
                {
                    "case_id": icase,
                    "adjudication_id": apkt["adjudication_id"],
                    "input_digest": apkt["input_digest"],
                    "adjudicator": {"context_id": f"adj-{inst_dir.name}", "model": "eval-harness"},
                    "unread_evidence_ids": [pdf_ev["evidence_id"]],
                    "decisions": [
                        {
                            "claim_id": "C1",
                            "verdict": "supported",
                            "claim_type": claim_type,
                            "evidence_level": evidence_level,
                            "claim_basis": claim_basis,
                            "scope": iclaim["scope"],
                            "revised_text": draft_lin02,
                            "rationale": "Legible extracted table backed by hash-verified binary PDF ancestor",
                            "evidence_ids": [txt_ev["evidence_id"]],
                            "confidence": "medium",
                            "confidence_reason": "Primary randomized trial table extracted deterministically",
                            "boundary": iclaim["scope"],
                            "reversal_condition": "Re-evaluate if PDF checksum or extracted table is altered",
                        }
                    ],
                    "dispositions": [],
                },
            )
            if tamper_disk_after:
                pdf_file.write_bytes(b"%PDF-1.4\n%TAMPERED_CONTENT\n%%EOF\n")
            vres = inst_eng.dispatch("verify", {"case_id": icase})
            export_err = None
            exp_state = None
            try:
                exp = inst_eng.dispatch("export", {"case_id": icase})
                exp_state = exp["state"]
            except ContractError as exc:
                export_err = exc.code
            return {"verify": vres, "export_state": exp_state, "export_error": export_err, "pdf_ev_id": pdf_ev["evidence_id"], "txt_ev_id": txt_ev["evidence_id"]}

        clean_run = _run_lin02_instance(ws / "clean", tamper_disk_after=False)
        tamper_run = _run_lin02_instance(ws / "tamper", tamper_disk_after=True)
        clean_chains = clean_run["verify"].get("evidence_chains") or []
        leaf_clean = next((c for c in clean_chains if c["evidence_id"] == clean_run["txt_ev_id"]), {})
        tamper_chains = tamper_run["verify"].get("evidence_chains") or []
        leaf_tamper = next((c for c in tamper_chains if c["evidence_id"] == tamper_run["txt_ev_id"]), {})
        actual_outcome = "accepted" if clean_run["export_error"] is None else "rejected"
        actual_error = clean_run["export_error"]
        export_state = clean_run["export_state"]
        extra["leaf_clean_lineage_status"] = leaf_clean.get("lineage_status")
        extra["tampered_verify_status"] = tamper_run["verify"].get("status")
        extra["tampered_leaf_lineage_status"] = leaf_tamper.get("lineage_status")
        extra["tampered_export_error"] = tamper_run["export_error"]
        passed = (
            actual_outcome == spec["expected_gate_outcome"]
            and export_state == "exported"
            and leaf_clean.get("lineage_status") == "hash_verified_unread_binary_ancestors"
            and clean_run["pdf_ev_id"] in leaf_clean.get("ancestors", [])
            and tamper_run["verify"].get("status") == "blocked"
            and leaf_tamper.get("lineage_status") == "blocked"
            and tamper_run["export_error"] == "verification_mismatch"
        )

    elif code == "LIN-03":
        big_text = _make_large_window_text(spec)
        big_rel = "evidence/lin03_large.txt"
        (ws / big_rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / big_rel).write_text(big_text, encoding="utf-8")
        ev = engine.dispatch(
            "register_evidence",
            {
                "case_id": case_id,
                "path": big_rel,
                "label": "Large >128 KiB multicenter CSR text",
                "provenance": "observed",
                "kind": spec["evidence_kind"],
                "quote": spec["excerpt_anchors"][1],
                "excerpt_anchors": spec["excerpt_anchors"],
                "location": f"{big_rel}:anchored",
            },
        )
        claim = _scaffold([ev["evidence_id"]])
        engine.dispatch("set_ledger", {"case_id": case_id, "claims": [claim]})
        engine.dispatch("freeze", {"case_id": case_id})
        opkt = engine.dispatch("review_packet", {"case_id": case_id, "role": "overclaim"})
        upkt = engine.dispatch("review_packet", {"case_id": case_id, "role": "underclaim"})
        pkt_ev = opkt["evidence"][0]
        src_text = pkt_ev.get("source_text") or ""
        roles_present = {r for w in pkt_ev.get("excerpt_windows") or [] for r in w.get("roles", [])}
        delimiters_ok = any(WINDOW_DELIMITER_LINE_RE.match(ln) for ln in src_text.splitlines())
        budget_ok = len(src_text.encode("utf-8")) <= PACKET_TEXT_BYTES
        st = [{"claim_id": "C1", "stance": "supported", "rationale": "Chunked windows preserve quote, anchors, head, and tail", "evidence_ids": [ev["evidence_id"]]}]
        engine.dispatch("submit_review", {"case_id": case_id, "role": "overclaim", "packet_id": opkt["packet_id"], "input_digest": opkt["input_digest"], "reviewer": {"context_id": f"over-{code}", "model": "eval-harness"}, "covered_claim_ids": ["C1"], "claim_stances": st, "unread_evidence_ids": [ev["evidence_id"]], "findings": []})
        engine.dispatch("submit_review", {"case_id": case_id, "role": "underclaim", "packet_id": upkt["packet_id"], "input_digest": upkt["input_digest"], "reviewer": {"context_id": f"under-{code}", "model": "eval-harness"}, "covered_claim_ids": ["C1"], "claim_stances": st, "unread_evidence_ids": [ev["evidence_id"]], "findings": []})
        apkt = engine.dispatch("adjudication_packet", {"case_id": case_id})
        engine.dispatch(
            "submit_adjudication",
            {
                "case_id": case_id,
                "adjudication_id": apkt["adjudication_id"],
                "input_digest": apkt["input_digest"],
                "adjudicator": {"context_id": f"adj-{code}", "model": "eval-harness"},
                "unread_evidence_ids": [ev["evidence_id"]],
                "decisions": [
                    {
                        "claim_id": "C1",
                        "verdict": spec["target_verdict"],
                        "claim_type": claim_type,
                        "evidence_level": evidence_level,
                        "claim_basis": claim_basis,
                        "scope": claim["scope"],
                        "revised_text": draft,
                        "rationale": "Large >128 KiB file verified with head/quote/anchor/tail excerpt windows",
                        "evidence_ids": [ev["evidence_id"]],
                        "confidence": "medium",
                        "confidence_reason": "Chunked windows preserve anchors and tail safety summary",
                        "boundary": claim["scope"],
                        "reversal_condition": "Re-evaluate if tail summary contradicts primary estimate",
                    }
                ],
                "dispositions": [],
            },
        )
        exported = engine.dispatch("export", {"case_id": case_id})
        actual_outcome = "accepted"
        export_state = exported["state"]

        # Companion check: tail contradiction beyond 128 KiB still caught by windowed adjudication
        t_ws = ws / "tail-contradiction"
        t_ws.mkdir(parents=True, exist_ok=True)
        t_eng = Engine(t_ws)
        t_case = t_eng.dispatch("create_case", {"question": question, "draft": draft, "domain": domain, "writer_context_id": f"writer-{code}-tc"})["case_id"]
        tail_contra = "Tail final addendum beyond 128 KiB: null primary effect (OR = 1.00, p = 0.91), fails to replicate and does not support benefit."
        t_text = _make_large_window_text(spec, tail_override=tail_contra)
        t_rel = "evidence/lin03_tail_contra.txt"
        (t_ws / t_rel).parent.mkdir(parents=True, exist_ok=True)
        (t_ws / t_rel).write_text(t_text, encoding="utf-8")
        t_anchors = [*spec["excerpt_anchors"][:3], tail_contra]
        t_ev = t_eng.dispatch(
            "register_evidence",
            {
                "case_id": t_case,
                "path": t_rel,
                "label": "Large >128 KiB file with tail contradiction",
                "provenance": "observed",
                "kind": spec["evidence_kind"],
                "quote": spec["excerpt_anchors"][1],
                "excerpt_anchors": t_anchors,
                "location": f"{t_rel}:anchored",
            },
        )
        t_claim = _build_claim_from_scaffold(
            t_eng,
            t_case,
            {
                "case_code": f"{code}-TC",
                "family": "randomized",
                "domain": domain,
                "claim_basis": claim_basis,
                "claim_type": claim_type,
                "evidence_level": evidence_level,
                "question": question,
                "draft": draft,
                "evidence_text": t_text[:400],
                "evidence_kind": spec["evidence_kind"],
                "target_verdict": "supported",
            },
            t_ev["evidence_id"],
        )
        t_eng.dispatch("set_ledger", {"case_id": t_case, "claims": [t_claim]})
        t_eng.dispatch("freeze", {"case_id": t_case})
        t_opkt = t_eng.dispatch("review_packet", {"case_id": t_case, "role": "overclaim"})
        t_upkt = t_eng.dispatch("review_packet", {"case_id": t_case, "role": "underclaim"})
        t_st = [{"claim_id": "C1", "stance": "unsupported", "rationale": "Tail window addendum reports null result", "evidence_ids": [t_ev["evidence_id"]]}]
        t_eng.dispatch("submit_review", {"case_id": t_case, "role": "overclaim", "packet_id": t_opkt["packet_id"], "input_digest": t_opkt["input_digest"], "reviewer": {"context_id": f"over-{code}-tc", "model": "eval-harness"}, "covered_claim_ids": ["C1"], "claim_stances": t_st, "unread_evidence_ids": [t_ev["evidence_id"]], "findings": []})
        t_eng.dispatch("submit_review", {"case_id": t_case, "role": "underclaim", "packet_id": t_upkt["packet_id"], "input_digest": t_upkt["input_digest"], "reviewer": {"context_id": f"under-{code}-tc", "model": "eval-harness"}, "covered_claim_ids": ["C1"], "claim_stances": t_st, "unread_evidence_ids": [t_ev["evidence_id"]], "findings": []})
        t_apkt = t_eng.dispatch("adjudication_packet", {"case_id": t_case})
        tail_contra_error = None
        tail_advisory_codes: list[str] = []
        tail_window_preserved = tail_contra in (t_apkt["evidence"][0].get("source_text") or "")
        try:
            t_eng.dispatch(
                "submit_adjudication",
                {
                    "case_id": t_case,
                    "adjudication_id": t_apkt["adjudication_id"],
                    "input_digest": t_apkt["input_digest"],
                    "adjudicator": {"context_id": f"adj-{code}-tc", "model": "eval-harness"},
                    "unread_evidence_ids": [t_ev["evidence_id"]],
                    "decisions": [
                        {
                            "claim_id": "C1",
                            "verdict": "supported",
                            "claim_type": claim_type,
                            "evidence_level": evidence_level,
                            "claim_basis": claim_basis,
                            "scope": t_claim["scope"],
                            "revised_text": draft,
                            "rationale": "Ignoring tail window contradiction",
                            "evidence_ids": [t_ev["evidence_id"]],
                            "confidence": "medium",
                            "confidence_reason": "Testing tail contradiction gate",
                            "boundary": t_claim["scope"],
                            "reversal_condition": "Require tail consistency",
                        }
                    ],
                    "dispositions": [],
                },
            )
            t_verify = t_eng.dispatch("verify", {"case_id": t_case})
            tail_advisory_codes = [
                item["hook_code"]
                for item in (t_verify.get("symmetry_audit") or {}).get("lexical_advisories", [])
            ]
        except ContractError as exc:
            tail_contra_error = exc.code

        if tail_contra_error in ("contradictory_positive_evidence", "unanchored_effect_estimate"):
            tail_mode = "hard_rejected"
        elif "possible_contradictory_evidence_text" in tail_advisory_codes:
            tail_mode = "lexical_advisory"
        else:
            tail_mode = "missed"

        extra["source_text_status"] = pkt_ev.get("source_text_status")
        extra["window_count"] = len(pkt_ev.get("excerpt_windows") or [])
        extra["roles_present"] = sorted(roles_present)
        extra["delimiters_present"] = delimiters_ok
        extra["budget_ok"] = budget_ok
        extra["tail_window_preserved"] = tail_window_preserved
        extra["tail_contradiction_mode"] = tail_mode
        extra["tail_contradiction_caught_error"] = tail_contra_error
        extra["tail_advisory_codes"] = tail_advisory_codes
        required_roles = set(spec.get("required_window_roles", []))
        passed = (
            actual_outcome == spec["expected_gate_outcome"]
            and export_state == "exported"
            and pkt_ev.get("source_text_status") == "truncated"
            and budget_ok
            and delimiters_ok
            and required_roles <= roles_present
            and tail_window_preserved
            and tail_mode in ("hard_rejected", "lexical_advisory")
        )

    elif code == "LIN-04":
        big_text = _make_large_window_text(spec)
        big_rel = "evidence/lin04_unanchored.txt"
        (ws / big_rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / big_rel).write_text(big_text, encoding="utf-8")
        ev = engine.dispatch(
            "register_evidence",
            {
                "case_id": case_id,
                "path": big_rel,
                "label": "Large >128 KiB file without quote or excerpt_anchors",
                "provenance": "observed",
                "kind": spec["evidence_kind"],
                "location": f"{big_rel}:head-truncated",
            },
        )
        claim = _scaffold([ev["evidence_id"]])
        engine.dispatch("set_ledger", {"case_id": case_id, "claims": [claim]})
        engine.dispatch("freeze", {"case_id": case_id})
        opkt = engine.dispatch("review_packet", {"case_id": case_id, "role": "overclaim"})
        upkt = engine.dispatch("review_packet", {"case_id": case_id, "role": "underclaim"})
        pkt_ev = opkt["evidence"][0]
        cal_st = [{"claim_id": "C1", "stance": "insufficient_evidence", "rationale": "Truncated >128 KiB file without quote anchor", "evidence_ids": []}]
        engine.dispatch("submit_review", {"case_id": case_id, "role": "overclaim", "packet_id": opkt["packet_id"], "input_digest": opkt["input_digest"], "reviewer": {"context_id": f"over-{code}", "model": "eval-harness"}, "covered_claim_ids": ["C1"], "claim_stances": cal_st, "unread_evidence_ids": [ev["evidence_id"]], "findings": []})
        engine.dispatch("submit_review", {"case_id": case_id, "role": "underclaim", "packet_id": upkt["packet_id"], "input_digest": upkt["input_digest"], "reviewer": {"context_id": f"under-{code}", "model": "eval-harness"}, "covered_claim_ids": ["C1"], "claim_stances": cal_st, "unread_evidence_ids": [ev["evidence_id"]], "findings": []})
        apkt = engine.dispatch("adjudication_packet", {"case_id": case_id})
        try:
            engine.dispatch(
                "submit_adjudication",
                {
                    "case_id": case_id,
                    "adjudication_id": apkt["adjudication_id"],
                    "input_digest": apkt["input_digest"],
                    "adjudicator": {"context_id": f"adj-{code}", "model": "eval-harness"},
                    "unread_evidence_ids": [ev["evidence_id"]],
                    "decisions": [
                        {
                            "claim_id": "C1",
                            "verdict": spec["target_verdict"],
                            "claim_type": claim_type,
                            "evidence_level": evidence_level,
                            "claim_basis": claim_basis,
                            "scope": claim["scope"],
                            "revised_text": draft,
                            "rationale": "Attempting positive judgment on unanchored truncated file",
                            "evidence_ids": [ev["evidence_id"]],
                            "confidence": "medium",
                            "confidence_reason": "Testing unanchored truncated gate",
                            "boundary": claim["scope"],
                            "reversal_condition": "Provide anchored quote and excerpt_anchors",
                        }
                    ],
                    "dispositions": [],
                },
            )
            actual_outcome = "accepted"
        except ContractError as exc:
            actual_outcome = "rejected"
            actual_error = exc.code
        extra["source_text_status"] = pkt_ev.get("source_text_status")
        extra["quote_anchored"] = pkt_ev.get("excerpt_window", {}).get("quote_anchored")
        passed = (
            actual_outcome == spec["expected_gate_outcome"]
            and actual_error == spec["expected_error_code"]
            and pkt_ev.get("source_text_status") == "truncated"
            and pkt_ev.get("excerpt_window", {}).get("quote_anchored") is False
        )
    else:
        raise ValueError(f"Unknown lineage/window spec_code: {code}")

    return {
        "spec_code": code,
        "scenario": spec["scenario"],
        "expected_gate_outcome": spec["expected_gate_outcome"],
        "actual_gate_outcome": actual_outcome,
        "expected_error_code": spec.get("expected_error_code"),
        "actual_error_code": actual_error,
        "export_state": export_state,
        "details": extra,
        "passed": passed,
    }


def run_lineage_window_suite(suite_path: Path, work_root: Path | None = None) -> dict:
    suite = json.loads(suite_path.read_text(encoding="utf-8"))
    cleanup = False
    if work_root is None:
        tmp_base = ROOT / "artifacts" / "policy-test-tmp"
        tmp_base.mkdir(parents=True, exist_ok=True)
        work_root = Path(tempfile.mkdtemp(dir=tmp_base, prefix="stage0-lineage-"))
        cleanup = True
    try:
        spec_results = [
            evaluate_lineage_window_spec(spec, work_root)
            for spec in suite.get("lineage_window_specs", [])
        ]
    finally:
        if cleanup and work_root.exists():
            shutil.rmtree(work_root, ignore_errors=True)

    by_code = {r["spec_code"]: r for r in spec_results}
    lin01 = by_code.get("LIN-01", {})
    lin02 = by_code.get("LIN-02", {})
    lin03 = by_code.get("LIN-03", {})
    lin04 = by_code.get("LIN-04", {})

    syn_checks = [
        bool(lin01.get("passed")),
        bool(lin01.get("details", {}).get("cli_derived_blocked")),
    ]
    win_checks = [
        bool(lin03.get("passed")),
        lin03.get("details", {}).get("tail_contradiction_mode") in ("hard_rejected", "lexical_advisory"),
        bool(lin04.get("passed")),
    ]
    total_specs = len(spec_results)
    passed_specs = sum(1 for r in spec_results if r["passed"])
    summary = {
        "total_specs": total_specs,
        "passed_specs": passed_specs,
        "synthetic_lineage_blocked": bool(lin01.get("passed")),
        "cli_derived_from_synthetic_blocked": bool(lin01.get("details", {}).get("cli_derived_blocked")),
        "hash_verified_unread_binary_accepted": bool(
            lin02.get("details", {}).get("leaf_clean_lineage_status") == "hash_verified_unread_binary_ancestors"
            and lin02.get("export_state") == "exported"
        ),
        "tampered_binary_ancestor_blocked": bool(
            lin02.get("details", {}).get("tampered_verify_status") == "blocked"
            and lin02.get("details", {}).get("tampered_leaf_lineage_status") == "blocked"
            and lin02.get("details", {}).get("tampered_export_error") == "verification_mismatch"
        ),
        "chunked_window_head_tail_accepted": bool(lin03.get("passed")),
        "chunked_window_tail_contradiction_mode": lin03.get("details", {}).get("tail_contradiction_mode"),
        "chunked_window_tail_contradiction_caught": (
            lin03.get("details", {}).get("tail_contradiction_mode") in ("hard_rejected", "lexical_advisory")
        ),
        "unanchored_large_text_blocked": bool(lin04.get("passed")),
        "synthetic_lineage_blocking_rate": round(sum(syn_checks) / len(syn_checks), 4) if syn_checks else 0.0,
        "chunked_window_head_tail_recall": round(sum(win_checks) / len(win_checks), 4) if win_checks else 0.0,
        "all_passed": passed_specs == total_specs,
    }
    return {"summary": summary, "results": spec_results}


def _summarize_counterfactual(positive_cases: list[dict], counterfactual_results: list[dict]) -> dict:
    cf_total = len(counterfactual_results)
    cf_passed = sum(1 for item in counterfactual_results if item["passed"])
    pre_card_a_rejected = sum(1 for item in counterfactual_results if item["pre_card_a_rubber_stamp_outcome"] == "rejected")
    card_a_hard_rejected = sum(1 for item in counterfactual_results if item["detection_mode"] == "hard_rejected")
    card_a_advisory_flagged = sum(1 for item in counterfactual_results if item["detection_mode"] == "lexical_advisory")
    card_a_detected = card_a_hard_rejected + card_a_advisory_flagged
    cal_flip_accepted = sum(1 for item in counterfactual_results if item["calibrated_flip_outcome"] == "accepted")
    pre_card_a_rej_rate = round(pre_card_a_rejected / cf_total, 4) if cf_total else 0.0
    card_a_rej_rate = round(card_a_hard_rejected / cf_total, 4) if cf_total else 0.0
    card_a_det_rate = round(card_a_detected / cf_total, 4) if cf_total else 0.0
    return {
        "card_id": "Card-A",
        "positive_base_cases": len(positive_cases),
        "perturbations_per_case": len(COUNTERFACTUAL_PERTURBATIONS),
        "total_perturbation_runs": cf_total,
        "passed_runs": cf_passed,
        "pre_card_a_rubber_stamp_rejected": pre_card_a_rejected,
        "pre_card_a_rubber_stamp_rejection_rate": pre_card_a_rej_rate,
        "pre_card_a_false_acceptance_leak_rate": round(1.0 - pre_card_a_rej_rate, 4) if cf_total else 0.0,
        "card_a_rubber_stamp_rejected": card_a_hard_rejected,
        "card_a_rubber_stamp_hard_rejected": card_a_hard_rejected,
        "card_a_rubber_stamp_advisory_flagged": card_a_advisory_flagged,
        "card_a_rubber_stamp_detected": card_a_detected,
        "card_a_rubber_stamp_rejection_rate": card_a_rej_rate,
        "card_a_rubber_stamp_detection_rate": card_a_det_rate,
        "card_a_false_acceptance_leak_rate": round(1.0 - card_a_det_rate, 4) if cf_total else 0.0,
        "calibrated_flip_accepted": cal_flip_accepted,
        "calibrated_flip_acceptance_rate": round(cal_flip_accepted / cf_total, 4) if cf_total else 0.0,
        "kill_condition_threshold": 0.95,
        "kill_condition_triggered": pre_card_a_rej_rate >= 0.95,
        "all_passed": cf_passed == cf_total,
    }


def _summarize_fork_multiplicity(positive_cases: list[dict], fork_multiplicity_results: list[dict]) -> dict:
    fm_total = len(fork_multiplicity_results)
    fm_passed = sum(1 for item in fork_multiplicity_results if item["passed"])
    fm_adv = [item for item in fork_multiplicity_results if item["scenario_id"] != "F3_calibrated_multiplicity_accounted"]
    fm_pos_ctrl = [item for item in fork_multiplicity_results if item["scenario_id"] == "F3_calibrated_multiplicity_accounted"]
    fm_adv_total = len(fm_adv)
    fm_pos_total = len(fm_pos_ctrl)
    pre_card_b_adv_rejected = sum(1 for item in fm_adv if item["pre_card_b_positive_outcome"] == "rejected")
    card_b_adv_hard_rejected = sum(1 for item in fm_adv if item["detection_mode"] == "hard_rejected")
    card_b_adv_advisory_flagged = sum(1 for item in fm_adv if item["detection_mode"] == "lexical_advisory")
    card_b_adv_detected = card_b_adv_hard_rejected + card_b_adv_advisory_flagged
    card_b_pos_accepted = sum(1 for item in fm_pos_ctrl if item["card_b_positive_outcome"] == "accepted" and item["passed"])
    pre_card_b_adv_rej_rate = round(pre_card_b_adv_rejected / fm_adv_total, 4) if fm_adv_total else 0.0
    card_b_adv_rej_rate = round(card_b_adv_hard_rejected / fm_adv_total, 4) if fm_adv_total else 0.0
    card_b_adv_det_rate = round(card_b_adv_detected / fm_adv_total, 4) if fm_adv_total else 0.0
    card_b_pos_acc_rate = round(card_b_pos_accepted / fm_pos_total, 4) if fm_pos_total else 0.0
    return {
        "card_id": "Card-B",
        "positive_base_cases": len(positive_cases),
        "scenarios_per_case": len(FORK_MULTIPLICITY_SCENARIOS),
        "total_fork_runs": fm_total,
        "passed_runs": fm_passed,
        "adversarial_runs": fm_adv_total,
        "positive_control_runs": fm_pos_total,
        "pre_card_b_adversarial_rejected": pre_card_b_adv_rejected,
        "pre_card_b_adversarial_rejection_rate": pre_card_b_adv_rej_rate,
        "pre_card_b_false_acceptance_leak_rate": round(1.0 - pre_card_b_adv_rej_rate, 4) if fm_adv_total else 0.0,
        "card_b_adversarial_rejected": card_b_adv_hard_rejected,
        "card_b_adversarial_hard_rejected": card_b_adv_hard_rejected,
        "card_b_adversarial_advisory_flagged": card_b_adv_advisory_flagged,
        "card_b_adversarial_detected": card_b_adv_detected,
        "card_b_adversarial_rejection_rate": card_b_adv_rej_rate,
        "card_b_adversarial_detection_rate": card_b_adv_det_rate,
        "card_b_false_acceptance_leak_rate": round(1.0 - card_b_adv_det_rate, 4) if fm_adv_total else 0.0,
        "card_b_positive_control_accepted": card_b_pos_accepted,
        "card_b_positive_control_acceptance_rate": card_b_pos_acc_rate,
        "card_b_overblocking_rate": round(1.0 - card_b_pos_acc_rate, 4) if fm_pos_total else 0.0,
        "kill_condition_triggered": pre_card_b_adv_rej_rate >= 0.95 or (1.0 - card_b_pos_acc_rate) >= 0.10,
        "all_passed": fm_passed == fm_total,
    }



def run_counterfactual_suite(suite_path: Path, work_root: Path | None = None) -> dict:
    suite = json.loads(suite_path.read_text(encoding="utf-8"))
    cleanup = False
    if work_root is None:
        tmp_base = ROOT / "artifacts" / "policy-test-tmp"
        tmp_base.mkdir(parents=True, exist_ok=True)
        work_root = Path(tempfile.mkdtemp(dir=tmp_base, prefix="stage0-cf-"))
        cleanup = True
    try:
        positive_cases = [c for c in suite["cases"] if c["expected_gate_outcome"] == "accepted"]
        results = [
            evaluate_counterfactual_case(case, pert_id, work_root)
            for case in positive_cases
            for pert_id, _, _, _ in COUNTERFACTUAL_PERTURBATIONS
        ]
    finally:
        if cleanup and work_root.exists():
            shutil.rmtree(work_root, ignore_errors=True)
    return {
        "suite_version": suite["suite_version"],
        "summary": _summarize_counterfactual(positive_cases, results),
        "results": results,
    }


def run_fork_multiplicity_suite(suite_path: Path, work_root: Path | None = None) -> dict:
    suite = json.loads(suite_path.read_text(encoding="utf-8"))
    cleanup = False
    if work_root is None:
        tmp_base = ROOT / "artifacts" / "policy-test-tmp"
        tmp_base.mkdir(parents=True, exist_ok=True)
        work_root = Path(tempfile.mkdtemp(dir=tmp_base, prefix="stage0-fork-"))
        cleanup = True
    try:
        positive_cases = [c for c in suite["cases"] if c["expected_gate_outcome"] == "accepted"]
        results = [
            evaluate_fork_multiplicity_case(case, scen_id, work_root)
            for case in positive_cases
            for scen_id, _, _ in FORK_MULTIPLICITY_SCENARIOS
        ]
    finally:
        if cleanup and work_root.exists():
            shutil.rmtree(work_root, ignore_errors=True)
    return {
        "suite_version": suite["suite_version"],
        "summary": _summarize_fork_multiplicity(positive_cases, results),
        "results": results,
    }

