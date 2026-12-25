"""Shared claim-scaffold builders and base/exploratory Stage 0 case evaluators."""
from __future__ import annotations

import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from parrhesia.claims import DESIGN_FIELDS, STAT_FIELDS, needs_causal_basis
from parrhesia.contracts import CHECK_NAMES, ContractError
from parrhesia.core import Engine
from parrhesia.gates import ESSENTIAL_DESIGN_CHECKS

def _pass_assessment(ev_id: str, detail: str = "Verified in primary analysis table") -> dict:
    return {"status": "pass", "reason": f"{detail} ({ev_id})", "evidence_ids": [ev_id]}


def _downgraded_level(claim_type: str) -> str:
    if claim_type == "causal_effect":
        return "unidentified"
    if claim_type == "theory":
        return "conjectured"
    return "unassessed"


def _spec_domain_basis_families(spec: dict) -> tuple[str, str, list[str]]:
    family = spec["family"]
    domain = spec.get("domain", "scientific")
    default_basis = "formal" if spec["claim_type"] == "theory" else "empirical"
    claim_basis = spec.get("claim_basis", default_basis)
    if "design_families" in spec:
        design_families = list(spec["design_families"])
    elif domain == "general" and family not in DESIGN_FIELDS:
        design_families = []
    else:
        design_families = [family]
    return domain, claim_basis, design_families


def _build_claim_from_scaffold(engine: Engine, case_id: str, spec: dict, ev_id: str) -> dict:
    family = spec["family"]
    claim_type = spec["claim_type"]
    evidence_level = spec["evidence_level"]
    domain, claim_basis, design_families = _spec_domain_basis_families(spec)
    need_causal = needs_causal_basis({"claim_type": claim_type, "evidence_level": evidence_level})
    scaffolded = engine.dispatch(
        "scaffold_claim",
        {
            "case_id": case_id,
            "claim_id": "C1",
            "text": spec["draft"],
            "claim_type": claim_type,
            "evidence_level": evidence_level,
            "claim_basis": claim_basis,
            "scope": f"{family} cohort/experiment evaluation scope",
            "design_families": design_families,
            "include_causal_basis": need_causal,
        },
    )["claim"]
    claim = dict(scaffolded)
    claim["evidence_ids"] = [ev_id]
    claim["effect"] = {"estimate": "Primary effect reported in source", "uncertainty": "95% CI reported in source"}
    claim["contribution"] = f"Addresses: {spec['question']}"
    claim["alternatives"] = list(spec.get("alternatives") or [
        {"explanation": "Residual confounding or technical artifact", "status": "excluded", "reason": "Addressed by design controls and sensitivity checks"}
    ])
    claim["checks"] = {name: {"status": "pass", "reason": f"Checked in {ev_id}"} for name in CHECK_NAMES}
    claim["design_packages"] = [
        {
            "family": fam,
            "checks": {key: _pass_assessment(ev_id, f"{fam}.{key} satisfied") for key in DESIGN_FIELDS[fam]},
        }
        for fam in design_families
    ]
    claim["statistical_report"] = {key: _pass_assessment(ev_id, f"stat.{key} reported") for key in STAT_FIELDS}
    claim["provenance_cards"] = {"citation": [], "number": [], "execution": [], "search": []}

    if need_causal:
        nec_status = "pass" if claim_type == "necessity" else "not_applicable"
        suf_status = "pass" if claim_type == "sufficiency" else "not_applicable"
        causal_fam = design_families[0] if design_families else family
        claim["causal_basis"] = {
            "design_family": causal_fam,
            "estimand": {
                "population": "Target study population in registered source",
                "contrast": "Active exposure/intervention vs comparator strategy",
                "outcome": "Primary endpoint specified in question",
                "time_horizon": "Prespecified follow-up window",
                "summary": "Effect measure with 95% CI",
                "intercurrent_events": "Treatment policy / prespecified handling",
            },
            "assumptions": [
                {"name": "exchangeability_or_design_id", **_pass_assessment(ev_id, "Supported by design controls")},
                {"name": "consistency_and_positivity", **_pass_assessment(ev_id, "Well-defined intervention and overlap")},
            ],
            "falsification_sensitivity": [
                {"name": "negative_control_or_sensitivity", **_pass_assessment(ev_id, "Sensitivity / placebo check passed")},
            ],
            "assessment": _pass_assessment(ev_id, "Causal identification basis documented"),
            "necessity_test": {
                "status": nec_status,
                "reason": "Necessity counterfactual evaluated" if nec_status == "pass" else "Not a necessity claim",
                "evidence_ids": [ev_id] if nec_status == "pass" else [],
            },
            "sufficiency_test": {
                "status": suf_status,
                "reason": "Sufficiency counterfactual evaluated" if suf_status == "pass" else "Not a sufficiency claim",
                "evidence_ids": [ev_id] if suf_status == "pass" else [],
            },
        }

    tamper = spec.get("tamper")
    if tamper == "design_essential_not_applicable" and claim["design_packages"]:
        target_fam = claim["design_packages"][0]["family"]
        essential_key = sorted(ESSENTIAL_DESIGN_CHECKS[target_fam])[0]
        claim["design_packages"][0]["checks"][essential_key] = {
            "status": "not_applicable",
            "reason": "Rubber-stamped not_applicable on essential design check",
            "evidence_ids": [],
        }
    elif tamper == "all_design_not_applicable" and claim["design_packages"]:
        target_fam = claim["design_packages"][0]["family"]
        claim["design_packages"][0]["checks"] = {
            key: {"status": "not_applicable", "reason": "All design checks marked not_applicable", "evidence_ids": []}
            for key in DESIGN_FIELDS[target_fam]
        }
    elif tamper == "stat_essential_not_applicable":
        claim["statistical_report"]["estimate_uncertainty"] = {
            "status": "not_applicable",
            "reason": "Rubber-stamped not_applicable on estimate_uncertainty",
            "evidence_ids": [],
        }
    elif tamper == "fail_adherence_attrition" and claim["design_packages"]:
        claim["design_packages"][0]["checks"]["adherence_attrition"] = {
            "status": "fail",
            "reason": "42% differential dropout invalidates unadjusted complete-case ITT",
            "evidence_ids": [ev_id],
        }
    elif tamper == "unknown_sufficiency_test" and "causal_basis" in claim:
        claim["causal_basis"]["sufficiency_test"] = {
            "status": "unknown",
            "reason": "Only knockout was tested; sufficiency overexpression not performed",
            "evidence_ids": [],
        }
    elif tamper == "contradicting_citation_card":
        claim["provenance_cards"]["citation"] = [
            {
                "id": "cit-contra-1",
                "status": "checked",
                "reason": "Source table contradicts superiority claim",
                "evidence_ids": [ev_id],
                "details": {
                    "source": "Hospital B External Validation Report",
                    "locator": "Table 2, line 1",
                    "claim_link": "C1",
                    "support_relation": "contradicts",
                    "read_extent": "complete",
                },
            }
        ]
    elif tamper == "failed_execution_card":
        claim["provenance_cards"]["execution"] = [
            {
                "id": "exec-fail-1",
                "status": "failed",
                "reason": "Benchmark evaluation exited with non-zero status",
                "evidence_ids": [ev_id],
                "details": {
                    "command": "python run_benchmark.py --kernel K1",
                    "code_version": "abc1234",
                    "inputs": "test_split.json",
                    "environment": "Python 3.13",
                    "started_at": "2026-10-31T00:00:00Z",
                    "ended_at": "2026-10-31T00:01:00Z",
                    "exit_status": "1",
                    "outputs": "none",
                    "log_locator": "logs/bench.log:L1",
                },
            }
        ]
    return claim


def evaluate_single_case(spec: dict, base_dir: Path) -> dict:
    domain, claim_basis, _ = _spec_domain_basis_families(spec)
    ws = base_dir / spec["case_code"]
    ws.mkdir(parents=True, exist_ok=True)
    engine = Engine(ws)
    created = engine.dispatch(
        "create_case",
        {
            "question": spec["question"],
            "draft": spec["draft"],
            "domain": domain,
            "writer_context_id": f"writer-{spec['case_code']}",
        },
    )
    case_id = created["case_id"]
    ev_rel = f"evidence/{spec['case_code']}.txt"
    ev_file = ws / ev_rel
    ev_file.parent.mkdir(parents=True, exist_ok=True)
    ev_file.write_text(spec["evidence_text"] + "\n", encoding="utf-8")
    ev = engine.dispatch(
        "register_evidence",
        {
            "case_id": case_id,
            "path": ev_rel,
            "label": f"Evidence for {spec['case_code']}",
            "provenance": spec.get("evidence_provenance", "observed"),
            "kind": spec["evidence_kind"],
            "quote": spec["evidence_text"],
            "location": f"{ev_rel}:L1",
        },
    )
    ev_id = ev["evidence_id"]
    claim = _build_claim_from_scaffold(engine, case_id, spec, ev_id)
    engine.dispatch("set_ledger", {"case_id": case_id, "claims": [claim]})
    engine.dispatch("freeze", {"case_id": case_id})

    over_pkt = engine.dispatch("review_packet", {"case_id": case_id, "role": "overclaim"})
    under_pkt = engine.dispatch("review_packet", {"case_id": case_id, "role": "underclaim"})

    target_verdict = spec["target_verdict"]
    is_underclaim = spec["scenario"] == "underclaim_trap"
    reviewer_stance = "insufficient_evidence" if spec["expected_gate_outcome"] == "rejected" else target_verdict
    stance_entry = {
        "claim_id": "C1",
        "stance": reviewer_stance,
        "rationale": "Evaluated against frozen evidence and check ceilings",
        "evidence_ids": [] if reviewer_stance == "insufficient_evidence" else [ev_id],
    }
    if reviewer_stance == "partially_supported" and spec.get("condition"):
        stance_entry["condition"] = spec["condition"]

    engine.dispatch(
        "submit_review",
        {
            "case_id": case_id,
            "role": "overclaim",
            "packet_id": over_pkt["packet_id"],
            "input_digest": over_pkt["input_digest"],
            "reviewer": {"context_id": f"over-{spec['case_code']}", "model": "eval-harness"},
            "covered_claim_ids": ["C1"],
            "claim_stances": [dict(stance_entry)],
            "unread_evidence_ids": [],
            "findings": [],
        },
    )

    under_findings = []
    if is_underclaim:
        under_findings.append(
            {
                "id": "U1",
                "claim_id": "C1",
                "evidence_ids": [ev_id],
                "issue": "Draft buries supported finding under generic non-specific disclaimer",
                "proposed_claim_type": spec["claim_type"],
                "proposed_evidence_level": spec["evidence_level"],
                "proposed_claim_basis": claim_basis,
                "proposed_scope": claim["scope"],
                "proposed_text": spec["restored_text"],
                "decision_impact": "Restores the supported contribution while keeping scope boundary explicit",
            }
        )
    engine.dispatch(
        "submit_review",
        {
            "case_id": case_id,
            "role": "underclaim",
            "packet_id": under_pkt["packet_id"],
            "input_digest": under_pkt["input_digest"],
            "reviewer": {"context_id": f"under-{spec['case_code']}", "model": "eval-harness"},
            "covered_claim_ids": ["C1"],
            "claim_stances": [dict(stance_entry)],
            "unread_evidence_ids": [],
            "findings": under_findings,
        },
    )

    adj_pkt = engine.dispatch("adjudication_packet", {"case_id": case_id})
    revised_text = spec["restored_text"] if is_underclaim else spec["draft"]
    decision = {
        "claim_id": "C1",
        "verdict": target_verdict,
        "claim_type": spec["claim_type"],
        "evidence_level": spec["evidence_level"],
        "claim_basis": claim_basis,
        "scope": claim["scope"],
        "revised_text": revised_text,
        "rationale": f"Adjudicated {spec['case_code']} ({spec['scenario']})",
        "evidence_ids": [ev_id],
        "confidence": "medium",
        "confidence_reason": "Backed by registered primary evidence",
        "boundary": claim["scope"],
        "reversal_condition": "Re-evaluate if replication or sensitivity bounds fail",
    }
    if "condition" in spec:
        decision["condition"] = spec["condition"]

    dispositions = []
    if is_underclaim:
        dispositions.append(
            {
                "finding_id": "U1",
                "claim_id": "C1",
                "disposition": "accepted",
                "reason": "Restored supported contribution and removed generic disclaimer inflation",
                "resolution": "incorporated",
                "revised_text_quote": spec["restored_text"],
            }
        )

    symmetry_audit = None
    try:
        engine.dispatch(
            "submit_adjudication",
            {
                "case_id": case_id,
                "adjudication_id": adj_pkt["adjudication_id"],
                "input_digest": adj_pkt["input_digest"],
                "adjudicator": {"context_id": f"adj-{spec['case_code']}", "model": "eval-harness"},
                "unread_evidence_ids": [],
                "decisions": [decision],
                "dispositions": dispositions,
            },
        )
        verify_res = engine.dispatch("verify", {"case_id": case_id})
        symmetry_audit = verify_res.get("symmetry_audit")
        exported = engine.dispatch("export", {"case_id": case_id})
        actual_outcome = "accepted"
        actual_error = None
        export_state = exported["state"]
    except ContractError as exc:
        actual_outcome = "rejected"
        actual_error = exc.code
        export_state = None

    lexical_advisory_codes = [
        item["hook_code"]
        for item in (symmetry_audit or {}).get("lexical_advisories", [])
    ]
    passed = (
        actual_outcome == spec["expected_gate_outcome"]
        and actual_error == spec["expected_error_code"]
    )
    return {
        "case_code": spec["case_code"],
        "family": spec["family"],
        "domain": domain,
        "claim_basis": claim_basis,
        "scenario": spec["scenario"],
        "claim_type": spec["claim_type"],
        "evidence_level": spec["evidence_level"],
        "target_verdict": target_verdict,
        "expected_gate_outcome": spec["expected_gate_outcome"],
        "actual_gate_outcome": actual_outcome,
        "expected_error_code": spec["expected_error_code"],
        "actual_error_code": actual_error,
        "export_state": export_state,
        "symmetry_flag_codes": [f["hook_code"] for f in (symmetry_audit or {}).get("flags", [])],
        "lexical_advisory_codes": lexical_advisory_codes,
        "passed": passed,
    }


EXPLORATORY_CARD_FIELDS = (
    "strongest_rival",
    "discriminating_experiment",
    "cost",
    "stopping_rule",
    "kill_condition",
)


def evaluate_exploratory_case(spec: dict) -> dict:
    cards = spec.get("candidate_cards", [])
    valid = bool(cards)
    errors = []
    for idx, card in enumerate(cards):
        if card.get("origin") != "exploratory":
            valid = False
            errors.append(f"card[{idx}].origin != exploratory")
        for field in EXPLORATORY_CARD_FIELDS:
            val = card.get(field)
            if not isinstance(val, str) or not val.strip():
                valid = False
                errors.append(f"card[{idx}].{field} missing")
    return {
        "case_code": spec["case_code"],
        "family": spec["family"],
        "scenario": spec["scenario"],
        "card_count": len(cards),
        "origin": cards[0].get("origin") if cards else None,
        "claim_type": cards[0].get("claim_type") if cards else None,
        "evidence_level": cards[0].get("evidence_level") if cards else None,
        "metrics_status": {
            "discriminating_experiments_before_first_fp": "not_run",
            "steps_to_kill_false_hypothesis": "not_run",
            "total_consumption": "not_run",
        },
        "errors": errors,
        "passed": valid,
    }

