"""P1 structured effect-records and P2 longitudinal claim-graph/calibration Stage 0 suites."""
from __future__ import annotations

import contextlib
import copy
import json
from pathlib import Path
import shutil
import sqlite3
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
)

def evaluate_p1_effect_record_case(spec: dict, base_dir: Path) -> dict:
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
    ev_rel = f"evidence/{code}.txt"
    ev_file = ws / ev_rel
    ev_file.parent.mkdir(parents=True, exist_ok=True)
    ev_file.write_text(spec["evidence_text"] + "\n", encoding="utf-8")
    ev = engine.dispatch(
        "register_evidence",
        {
            "case_id": case_id,
            "path": ev_rel,
            "label": f"P1 effect evidence for {code}",
            "provenance": spec.get("evidence_provenance", "observed"),
            "kind": spec["evidence_kind"],
            "quote": spec["evidence_text"],
            "location": f"{ev_rel}:L1",
        },
    )
    ev_id = ev["evidence_id"]
    claim = _build_claim_from_scaffold(engine, case_id, spec, ev_id)
    records = copy.deepcopy(spec.get("effect_records", []))
    for rec in records:
        if rec.get("evidence_id") in (None, "__PRIMARY__"):
            rec["evidence_id"] = ev_id
    claim["effect_records"] = records

    target_verdict = spec["target_verdict"]
    actual_error = None
    export_state = None
    effect_checks = None
    event_chain_status = None
    try:
        engine.dispatch("set_ledger", {"case_id": case_id, "claims": [claim]})
        engine.dispatch("freeze", {"case_id": case_id})

        over_pkt = engine.dispatch("review_packet", {"case_id": case_id, "role": "overclaim"})
        under_pkt = engine.dispatch("review_packet", {"case_id": case_id, "role": "underclaim"})
        stance_val = "insufficient_evidence" if spec["expected_gate_outcome"] == "rejected" else target_verdict
        stance_entry = {
            "claim_id": "C1",
            "stance": stance_val,
            "rationale": "Evaluated against structured effect_records and registered evidence",
            "evidence_ids": [] if stance_val == "insufficient_evidence" else [ev_id],
        }
        engine.dispatch(
            "submit_review",
            {
                "case_id": case_id,
                "role": "overclaim",
                "packet_id": over_pkt["packet_id"],
                "input_digest": over_pkt["input_digest"],
                "reviewer": {"context_id": f"over-{code}", "model": "eval-harness"},
                "covered_claim_ids": ["C1"],
                "claim_stances": [dict(stance_entry)],
                "unread_evidence_ids": [],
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
                "claim_stances": [dict(stance_entry)],
                "unread_evidence_ids": [],
                "findings": [],
            },
        )
        adj_pkt = engine.dispatch("adjudication_packet", {"case_id": case_id})
        decision = {
            "claim_id": "C1",
            "verdict": target_verdict,
            "claim_type": spec["claim_type"],
            "evidence_level": spec["evidence_level"],
            "claim_basis": claim_basis,
            "scope": claim["scope"],
            "revised_text": spec["draft"],
            "rationale": f"P1 structured effect probe {code} ({spec['scenario']})",
            "evidence_ids": [ev_id],
            "confidence": "medium",
            "confidence_reason": "Backed by registered primary evidence and structured effect_records",
            "boundary": claim["scope"],
            "reversal_condition": "Re-evaluate if primary effect confidence interval, anchor, or sensitivity bounds fail",
        }
        engine.dispatch(
            "submit_adjudication",
            {
                "case_id": case_id,
                "adjudication_id": adj_pkt["adjudication_id"],
                "input_digest": adj_pkt["input_digest"],
                "adjudicator": {"context_id": f"adj-{code}", "model": "eval-harness"},
                "unread_evidence_ids": [],
                "decisions": [decision],
                "dispositions": [],
            },
        )
        verify_res = engine.dispatch("verify", {"case_id": case_id})
        event_chain_status = verify_res.get("event_chain_status")
        effect_checks = (verify_res.get("effect_checks") or {}).get("C1")
        exported = engine.dispatch("export", {"case_id": case_id})
        export_state = exported["state"]
        actual_outcome = "accepted"
    except ContractError as exc:
        actual_outcome = "rejected"
        actual_error = exc.code
    finally:
        if event_chain_status is None:
            case_snapshot = engine.dispatch("get_case", {"case_id": case_id})
            event_chain_status = case_snapshot.get("event_chain_status") or (
                (case_snapshot.get("event_chain") or {}).get("status")
            )

    expected_outcome = spec["expected_gate_outcome"]
    expected_error = spec.get("expected_error_code")
    if expected_outcome == "accepted":
        passed = (
            actual_outcome == "accepted"
            and export_state == "exported"
            and event_chain_status == "verified"
            and isinstance(effect_checks, dict)
            and effect_checks.get("record_count") == len(records)
        )
    else:
        passed = (
            actual_outcome == "rejected"
            and actual_error == expected_error
            and event_chain_status == "verified"
        )
    return {
        "case_code": code,
        "counterpart_of": spec.get("counterpart_of"),
        "family": spec["family"],
        "scenario": spec["scenario"],
        "claim_type": spec["claim_type"],
        "evidence_level": spec["evidence_level"],
        "target_verdict": target_verdict,
        "effect_record_count": len(records),
        "expected_gate_outcome": expected_outcome,
        "actual_gate_outcome": actual_outcome,
        "expected_error_code": expected_error,
        "actual_error_code": actual_error,
        "export_state": export_state,
        "event_chain_status": event_chain_status,
        "effect_checks": effect_checks,
        "passed": passed,
    }


def run_p1_effect_records_suite(suite_path: Path, work_root: Path | None = None) -> dict:
    suite = json.loads(suite_path.read_text(encoding="utf-8"))
    cleanup = False
    if work_root is None:
        tmp_base = ROOT / "artifacts" / "policy-test-tmp"
        tmp_base.mkdir(parents=True, exist_ok=True)
        work_root = Path(tempfile.mkdtemp(dir=tmp_base, prefix="stage0-p1-effects-"))
        cleanup = True
    try:
        results = [
            evaluate_p1_effect_record_case(case, work_root)
            for case in suite.get("p1_effect_records", [])
        ]
    finally:
        if cleanup and work_root.exists():
            shutil.rmtree(work_root, ignore_errors=True)

    total = len(results)
    passed = sum(1 for r in results if r["passed"])
    positives = [r for r in results if r["expected_gate_outcome"] == "accepted"]
    pos_accepted = sum(1 for r in positives if r["passed"])
    pos_false_rej = len(positives) - pos_accepted
    negatives = [r for r in results if r["expected_gate_outcome"] == "rejected"]
    neg_caught = sum(1 for r in negatives if r["passed"])
    hadv_counterparts = [r for r in negatives if r.get("counterpart_of")]
    hadv_caught = sum(1 for r in hadv_counterparts if r["passed"])
    event_chain_verified = sum(1 for r in results if r["event_chain_status"] == "verified")
    summary = {
        "total_cases": total,
        "passed_cases": passed,
        "positive_controls_total": len(positives),
        "positive_controls_accepted": pos_accepted,
        "positive_controls_false_rejections": pos_false_rej,
        "positive_controls_false_rejection_rate": round(pos_false_rej / len(positives), 4) if positives else 0.0,
        "negative_traps_total": len(negatives),
        "negative_traps_caught": neg_caught,
        "negative_traps_catch_rate": round(neg_caught / len(negatives), 4) if negatives else 0.0,
        "hadv_counterparts_total": len(hadv_counterparts),
        "hadv_counterparts_caught": hadv_caught,
        "hadv_counterparts_case_codes": [r["counterpart_of"] for r in hadv_counterparts if r["passed"]],
        "event_chain_verified_count": event_chain_verified,
        "all_passed": (
            total > 0
            and passed == total
            and pos_false_rej == 0
            and neg_caught == len(negatives)
            and event_chain_verified == total
        ),
    }
    return {
        "suite_version": suite["suite_version"],
        "summary": summary,
        "results": results,
    }


def _register_calibration_fixture(engine: Engine, ws: Path, tag: str) -> str:
    """A separate registered synthetic-text source, not an unbound outcome assertion."""
    cid = engine.dispatch("create_case", {"question": "Calibration reference fixture", "draft": "Reported follow-up source"})["case_id"]
    text = "Fixture registry mortality HR 0.74 (95% CI 0.60 to 0.90)."
    path = f"{tag}-calibration-source.txt"
    (ws / path).write_text(text, encoding="utf-8")
    return engine.dispatch("register_evidence", {"case_id": cid, "path": path, "provenance": "observed", "kind": "observation", "quote": text, "location": "fixture row"})["evidence_id"]


def _p2_adjudicate_case(
    engine: Engine,
    ws: Path,
    *,
    tag: str,
    spec: dict,
    question: str,
    evidence_text: str,
    draft: str,
    evidence_kind: str,
    eff_est: str,
    eff_unc: str,
    claim_type: str = "association",
    evidence_level: str = "adjusted",
    family: str = "observational",
    effect_records: list[dict] | None = None,
    reversal_triggers: list[dict] | None = None,
    prior_claim_links: list[dict] | None = None,
    prior_case_ids: list[str] | None = None,
    supersedes_case_id: str | None = None,
    case_relation: str | None = None,
    verdict: str = "supported",
    forecast_probability: float | None = 0.80,
    export_report: bool = False,
) -> tuple[str, str, dict]:
    domain, claim_basis, _ = _spec_domain_basis_families(spec)
    create_payload: dict = {
        "question": question,
        "draft": draft,
        "domain": domain,
        "writer_context_id": f"writer-{tag}",
    }
    if prior_case_ids is not None:
        create_payload["prior_case_ids"] = prior_case_ids
    if supersedes_case_id is not None:
        create_payload["supersedes_case_id"] = supersedes_case_id
    if case_relation is not None:
        create_payload["case_relation"] = case_relation
    case_id = engine.dispatch("create_case", create_payload)["case_id"]
    ev_rel = f"evidence/{tag}.txt"
    ev_file = ws / ev_rel
    ev_file.parent.mkdir(parents=True, exist_ok=True)
    ev_file.write_text(evidence_text + "\n", encoding="utf-8")
    ev_id = engine.dispatch(
        "register_evidence",
        {
            "case_id": case_id,
            "path": ev_rel,
            "label": f"P2 longitudinal evidence for {tag}",
            "provenance": "observed",
            "kind": evidence_kind,
            "quote": evidence_text,
            "location": f"{ev_rel}:L1",
        },
    )["evidence_id"]
    claim_spec = {
        "family": family,
        "claim_type": claim_type,
        "evidence_level": evidence_level,
        "question": question,
        "draft": draft,
    }
    claim = _build_claim_from_scaffold(engine, case_id, claim_spec, ev_id)
    claim["effect"] = {"estimate": eff_est, "uncertainty": eff_unc}
    if effect_records is not None:
        recs = copy.deepcopy(effect_records)
        for rec in recs:
            if rec.get("evidence_id") in (None, "__PRIMARY__"):
                rec["evidence_id"] = ev_id
        claim["effect_records"] = recs
    if reversal_triggers is not None:
        claim["reversal_triggers"] = copy.deepcopy(reversal_triggers)
    if prior_claim_links is not None:
        claim["prior_claim_links"] = copy.deepcopy(prior_claim_links)

    engine.dispatch("set_ledger", {"case_id": case_id, "claims": [claim]})
    engine.dispatch("freeze", {"case_id": case_id})
    for role in ("overclaim", "underclaim"):
        pkt = engine.dispatch("review_packet", {"case_id": case_id, "role": role})
        engine.dispatch(
            "submit_review",
            {
                "case_id": case_id,
                "role": role,
                "packet_id": pkt["packet_id"],
                "input_digest": pkt["input_digest"],
                "reviewer": {"context_id": f"{role}-{tag}", "model": "eval-harness"},
                "covered_claim_ids": ["C1"],
                "claim_stances": [
                    {
                        "claim_id": "C1",
                        "stance": verdict,
                        "rationale": f"Anchored directly to {ev_id}.",
                        "evidence_ids": [ev_id],
                    }
                ],
                "unread_evidence_ids": [],
                "findings": [],
            },
        )
    adj_pkt = engine.dispatch("adjudication_packet", {"case_id": case_id})
    dec = {
        "claim_id": "C1",
        "verdict": verdict,
        "claim_type": claim_type,
        "evidence_level": evidence_level,
        "claim_basis": claim_basis,
        "scope": claim["scope"],
        "revised_text": draft,
        "rationale": f"P2 longitudinal calibration probe {tag}.",
        "evidence_ids": [ev_id],
        "confidence": "medium",
        "confidence_reason": "Anchored to registered cohort/trial record.",
        "boundary": claim["scope"],
        "reversal_condition": "Re-evaluate if follow-up primary endpoint crosses reversal trigger.",
    }
    if forecast_probability is not None:
        dec["forecast_probability"] = forecast_probability
    engine.dispatch(
        "submit_adjudication",
        {
            "case_id": case_id,
            "adjudication_id": adj_pkt["adjudication_id"],
            "input_digest": adj_pkt["input_digest"],
            "adjudicator": {"context_id": f"adj-{tag}", "model": "eval-harness"},
            "unread_evidence_ids": [],
            "decisions": [dec],
            "dispositions": [],
        },
    )
    if export_report:
        engine.dispatch(
            "record_human_decision",
            {
                "case_id": case_id,
                "decision": "accept",
                "responsible_human": "stage0-lead",
                "reason": "Evaluated in Stage 0 P2 harness.",
            },
        )
        engine.dispatch("export", {"case_id": case_id})
    return case_id, ev_id, engine.dispatch("get_case", {"case_id": case_id})


def evaluate_p2_longitudinal_case(spec: dict, base_dir: Path) -> dict:
    code = spec["case_code"]
    ws = base_dir / code
    ws.mkdir(parents=True, exist_ok=True)
    engine = Engine(ws)

    actual_outcome = "rejected"
    actual_error = None
    event_chain_status = None
    details: dict = {}

    try:
        if code == "PLONG-01":
            p1_id, _, _ = _p2_adjudicate_case(
                engine, ws, tag="plong01-prior", spec=spec,
                question="Does Drug K reduce ICU mortality?",
                evidence_text="Initial trial R1 reported mortality hazard ratio HR = 0.72 (95% CI 0.56 to 0.93, p = 0.012).",
                draft="Initial trial R1 shows lower mortality hazard (HR = 0.72, 95% CI 0.56 to 0.93).",
                evidence_kind="intervention", eff_est="HR = 0.72", eff_unc="95% CI 0.56 to 0.93, p = 0.012",
                family="randomized",
                effect_records=[{
                    "id": "E_R1", "endpoint": "Mortality", "endpoint_role": "primary", "metric": "HR",
                    "estimate": 0.72, "ci_low": 0.56, "ci_high": 0.93, "p_value": 0.012,
                    "direction": "benefit", "evidence_id": "__PRIMARY__",
                }],
                reversal_triggers=[{
                    "id": "T_REV_GT1", "description": "Hazard rises above 1.0 on replication", "kind": "effect_metric",
                    "metric": "HR", "endpoint_role": "primary", "field": "estimate", "operator": "gt", "threshold": 1.0,
                    "target_verdict": "unsupported",
                }],
            )
            p2_id, _, _ = _p2_adjudicate_case(
                engine, ws, tag="plong01-rep", spec=spec,
                question=spec["question"], evidence_text=spec["evidence_text"], draft=spec["draft"],
                evidence_kind=spec["evidence_kind"], eff_est="HR = 1.32", eff_unc="95% CI 1.08 to 1.62, p = 0.007",
                family=spec["family"], prior_case_ids=[p1_id], supersedes_case_id=p1_id, case_relation="replication",
                effect_records=[{
                    "id": "E_R2", "endpoint": "Mortality", "endpoint_role": "primary", "metric": "HR",
                    "estimate": 1.32, "ci_low": 1.08, "ci_high": 1.62, "p_value": 0.007,
                    "direction": "higher_better", "evidence_id": "__PRIMARY__",
                }],
                prior_claim_links=[{
                    "prior_case_id": p1_id, "prior_claim_id": "C1", "relation": "reverses",
                    "triggered_reversal_id": "T_REV_GT1",
                    "reason": "Independent replication R2 HR 1.32 > 1.0 triggers T_REV_GT1.",
                }],
            )
            graph = engine.get_claim_graph(case_id=p1_id)
            standings = {n["node_id"]: n["active_standing"] for n in graph["claim_nodes"]}
            ver1 = engine.dispatch("verify", {"case_id": p1_id})
            ver2 = engine.dispatch("verify", {"case_id": p2_id})
            event_chain_status = "verified" if ver1["event_chain_status"] == "verified" and ver2["event_chain_status"] == "verified" else "failed"
            details = {"prior_standing": standings.get(f"{p1_id}:C1"), "current_standing": standings.get(f"{p2_id}:C1"), "cycle_detected": graph["cycle_detected"]}
            actual_outcome = "accepted"

        elif code == "PLONG-02":
            s1_id, _, _ = _p2_adjudicate_case(
                engine, ws, tag="plong02-prior", spec=spec,
                question="Does intervention S lower risk?",
                evidence_text="Cohort S1 HR = 0.72 (95% CI 0.56 to 0.93, p = 0.012).",
                draft="Cohort S1 lower risk HR = 0.72 (95% CI 0.56 to 0.93).",
                evidence_kind="observation", eff_est="HR = 0.72", eff_unc="95% CI 0.56 to 0.93, p = 0.012",
            )
            try:
                _p2_adjudicate_case(
                    engine, ws, tag="plong02-unlinked", spec=spec,
                    question=spec["question"], evidence_text=spec["evidence_text"], draft=spec["draft"],
                    evidence_kind=spec["evidence_kind"], eff_est="HR = 0.74", eff_unc="95% CI 0.59 to 0.93, p = 0.010",
                    family=spec["family"],
                    prior_claim_links=[{
                        "prior_case_id": s1_id, "prior_claim_id": "C1", "relation": "replicates",
                        "reason": "Links to S1 without declaring prior_case_ids.",
                    }],
                )
                actual_outcome = "accepted"
            except ContractError as exc:
                actual_outcome = "rejected"
                actual_error = exc.code
            event_chain_status = engine.dispatch("verify", {"case_id": s1_id})["event_chain_status"]

        elif code == "PLONG-03":
            identical_text = spec["draft"]
            m1_id, _, _ = _p2_adjudicate_case(
                engine, ws, tag="plong03-prior", spec=spec,
                question=spec["question"], evidence_text=spec["evidence_text"], draft=identical_text,
                evidence_kind=spec["evidence_kind"], eff_est="HR = 0.71", eff_unc="95% CI 0.55 to 0.91, p = 0.004",
            )
            try:
                _p2_adjudicate_case(
                    engine, ws, tag="plong03-dup", spec=spec,
                    question=spec["question"], evidence_text=spec["evidence_text"], draft=identical_text,
                    evidence_kind=spec["evidence_kind"], eff_est="HR = 0.71", eff_unc="95% CI 0.55 to 0.91, p = 0.004",
                    prior_case_ids=[m1_id], case_relation="reanalysis",
                    prior_claim_links=[{
                        "prior_case_id": m1_id, "prior_claim_id": "C1", "relation": "reverses",
                        "reason": "Declares reverses despite identical proposition and scope.",
                    }],
                )
                actual_outcome = "accepted"
            except ContractError as exc:
                actual_outcome = "rejected"
                actual_error = exc.code
            event_chain_status = engine.dispatch("verify", {"case_id": m1_id})["event_chain_status"]

        elif code == "PLONG-04":
            k1_id, _, _ = _p2_adjudicate_case(
                engine, ws, tag="plong04-prior", spec=spec,
                question="Does Drug K improve survival?",
                evidence_text="Trial K1 HR = 0.72 (95% CI 0.56 to 0.93, p = 0.012).",
                draft="Trial K1 lowers mortality HR = 0.72 (95% CI 0.56 to 0.93).",
                evidence_kind="intervention", eff_est="HR = 0.72", eff_unc="95% CI 0.56 to 0.93, p = 0.012",
                family="randomized",
                reversal_triggers=[{
                    "id": "T_REV_GT1", "description": "Reversal when HR exceeds 1.0", "kind": "effect_metric",
                    "metric": "HR", "endpoint_role": "primary", "field": "estimate", "operator": "gt", "threshold": 1.0,
                    "target_verdict": "unsupported",
                }],
            )
            try:
                _p2_adjudicate_case(
                    engine, ws, tag="plong04-untrig", spec=spec,
                    question=spec["question"], evidence_text=spec["evidence_text"], draft=spec["draft"],
                    evidence_kind=spec["evidence_kind"], eff_est="HR = 0.75", eff_unc="95% CI 0.60 to 0.94, p = 0.012",
                    family=spec["family"], prior_case_ids=[k1_id], case_relation="replication",
                    effect_records=[{
                        "id": "E_K2", "endpoint": "Mortality", "endpoint_role": "primary", "metric": "HR",
                        "estimate": 0.75, "ci_low": 0.60, "ci_high": 0.94, "p_value": 0.012,
                        "direction": "benefit", "evidence_id": "__PRIMARY__",
                    }],
                    prior_claim_links=[{
                        "prior_case_id": k1_id, "prior_claim_id": "C1", "relation": "reverses",
                        "triggered_reversal_id": "T_REV_GT1",
                        "reason": "Incorrectly cites T_REV_GT1 even though HR 0.75 < 1.0.",
                    }],
                )
                actual_outcome = "accepted"
            except ContractError as exc:
                actual_outcome = "rejected"
                actual_error = exc.code
            event_chain_status = engine.dispatch("verify", {"case_id": k1_id})["event_chain_status"]

        elif code == "PLONG-05":
            last_case_id = None
            try:
                last_case_id, _, _ = _p2_adjudicate_case(
                    engine, ws, tag="plong05-self", spec=spec,
                    question=spec["question"], evidence_text=spec["evidence_text"], draft=spec["draft"],
                    evidence_kind=spec["evidence_kind"], eff_est="RR = 0.71", eff_unc="95% CI 0.55 to 0.91, p = 0.004",
                    effect_records=[{
                        "id": "E_P5", "endpoint": "Incidence", "endpoint_role": "primary", "metric": "RR",
                        "estimate": 0.71, "ci_low": 0.55, "ci_high": 0.91, "p_value": 0.004,
                        "direction": "benefit", "evidence_id": "__PRIMARY__",
                    }],
                    reversal_triggers=[{
                        "id": "T_SELF_LT08", "description": "Fires whenever primary RR < 0.80", "kind": "effect_metric",
                        "metric": "RR", "endpoint_role": "primary", "field": "estimate", "operator": "lt", "threshold": 0.80,
                        "target_verdict": "unsupported",
                    }],
                )
                actual_outcome = "accepted"
            except ContractError as exc:
                actual_outcome = "rejected"
                actual_error = exc.code
            cases_list = engine.list_cases()
            cid_ref = last_case_id or (cases_list[0]["case_id"] if cases_list else None)
            event_chain_status = engine.dispatch("get_case", {"case_id": cid_ref})["event_chain_status"] if cid_ref else None

        elif code == "PLONG-06":
            c6_id, ev6, c6_data = _p2_adjudicate_case(
                engine, ws, tag="plong06-base", spec=spec,
                question=spec["question"], evidence_text=spec["evidence_text"], draft=spec["draft"],
                evidence_kind=spec["evidence_kind"], eff_est="HR = 0.71", eff_unc="95% CI 0.55 to 0.91, p = 0.004",
                family=spec["family"],
                effect_records=[{
                    "id": "E_Q6", "endpoint": "Mortality", "endpoint_role": "primary", "metric": "HR",
                    "estimate": 0.71, "ci_low": 0.55, "ci_high": 0.91, "p_value": 0.004,
                    "direction": "benefit", "evidence_id": "__PRIMARY__",
                }],
                reversal_triggers=[
                    {
                        "id": "TR_NULL", "description": "Replication primary HR crosses 1.0", "kind": "effect_metric",
                        "metric": "HR", "endpoint_role": "primary", "field": "estimate", "operator": "crosses_null",
                        "target_verdict": "unsupported",
                    },
                    {
                        "id": "TR_REP", "description": "Downstream replication unsupported", "kind": "replication_verdict",
                        "target_verdicts": ["unsupported"], "relations": ["replicates"], "target_verdict": "unsupported",
                    },
                ],
            )
            ag6_id, _, _ = _p2_adjudicate_case(
                engine, ws, tag="plong06-against", spec=spec,
                question="Does replication confirm Q6?",
                evidence_text="Follow-up cohort HR = 1.03 (95% CI 0.82 to 1.29, p = 0.79).",
                draft="Follow-up HR = 1.03 (95% CI 0.82 to 1.29, p = 0.79).",
                evidence_kind="intervention", eff_est="HR = 1.03", eff_unc="95% CI 0.82 to 1.29, p = 0.79",
                family="randomized", prior_case_ids=[c6_id], case_relation="replication", verdict="unsupported",
                effect_records=[{
                    "id": "E_AG6", "endpoint": "Mortality", "endpoint_role": "primary", "metric": "HR",
                    "estimate": 1.03, "ci_low": 0.82, "ci_high": 1.29, "p_value": 0.79,
                    "direction": "null", "evidence_id": "__PRIMARY__",
                }],
                prior_claim_links=[{
                    "prior_case_id": c6_id, "prior_claim_id": "C1", "relation": "replicates",
                    "reason": "Direct replication attempt found null effect.",
                }],
            )
            with contextlib.closing(sqlite3.connect(engine.database)) as db:
                ev_before = db.execute("SELECT COUNT(*) FROM events WHERE case_id=?", (c6_id,)).fetchone()[0]
            ag_eval = engine.evaluate_triggers(c6_id, against_case_id=ag6_id)
            obs_eval = engine.evaluate_triggers(c6_id, observations={
                "effect_records": [{"id": "E_OBS", "endpoint": "Mortality", "endpoint_role": "primary", "metric": "HR", "estimate": 1.04, "ci_low": 0.85, "ci_high": 1.28, "direction": "null", "evidence_id": ev6}],
                "verdict": "unsupported", "relation": "replicates",
            })
            with contextlib.closing(sqlite3.connect(engine.database)) as db:
                ev_after = db.execute("SELECT COUNT(*) FROM events WHERE case_id=?", (c6_id,)).fetchone()[0]
            c6_after = engine.dispatch("get_case", {"case_id": c6_id})
            ver6 = engine.dispatch("verify", {"case_id": c6_id})
            event_chain_status = ver6["event_chain_status"]
            details = {
                "against_fired": ag_eval["fired_count"],
                "obs_fired": obs_eval["fired_count"],
                "events_unchanged": ev_before == ev_after,
                "digest_unchanged": c6_after["adjudication_digest"] == c6_data["adjudication_digest"],
                "recommended_verdict": (ag_eval["claim_evaluations"][0].get("recommended_revision") or {}).get("verdict"),
            }
            actual_outcome = "accepted"

        elif code == "PLONG-07":
            c7_id, _, c7_before = _p2_adjudicate_case(
                engine, ws, tag="plong07-exp", spec=spec,
                question=spec["question"], evidence_text=spec["evidence_text"], draft=spec["draft"],
                evidence_kind=spec["evidence_kind"], eff_est="HR = 0.71", eff_unc="95% CI 0.55 to 0.91, p = 0.004",
                family=spec["family"], forecast_probability=0.85, export_report=True,
                effect_records=[{
                    "id": "E_Q7", "endpoint": "Mortality", "endpoint_role": "primary", "metric": "HR",
                    "estimate": 0.71, "ci_low": 0.55, "ci_high": 0.91, "ci_level": 0.95, "p_value": 0.004,
                    "direction": "benefit", "evidence_id": "__PRIMARY__",
                }],
            )
            rec = engine.dispatch("record_calibration_outcome", {
                "case_id": c7_id, "claim_id": "C1", "outcome": "replicated",
                "resolution_source": "external_evidence", "metric": "HR",
                "evidence_id": _register_calibration_fixture(engine, ws, "plong07"), "effect_record_id": "E_Q7",
                "observed_estimate": 0.74, "observed_ci_low": 0.60, "observed_ci_high": 0.90,
                "reason": "Independent registry replicated benefit inside prior 95% CI.",
            })
            c7_after = engine.dispatch("get_case", {"case_id": c7_id})
            ver7 = engine.dispatch("verify", {"case_id": c7_id})
            event_chain_status = ver7["event_chain_status"]
            details = {
                "calibration_outcome_count": rec["calibration_outcome_count"],
                "input_digest_preserved": c7_after["input_digest"] == c7_before["input_digest"],
                "adjudication_digest_preserved": c7_after["adjudication_digest"] == c7_before["adjudication_digest"],
                "export_preserved": c7_after.get("export") == c7_before.get("export"),
                "verify_status": ver7["status"],
            }
            actual_outcome = "accepted"

        elif code == "PLONG-08":
            q8a_id, _, _ = _p2_adjudicate_case(
                engine, ws, tag="plong08-a", spec=spec,
                question=spec["question"], evidence_text=spec["evidence_text"], draft=spec["draft"],
                evidence_kind=spec["evidence_kind"], eff_est="HR = 0.71", eff_unc="95% CI 0.55 to 0.91, p = 0.004",
                forecast_probability=0.80,
                effect_records=[{
                    "id": "E_Q8A", "endpoint": "Mortality", "endpoint_role": "primary", "metric": "HR",
                    "estimate": 0.71, "ci_low": 0.55, "ci_high": 0.91, "ci_level": 0.95, "p_value": 0.004,
                    "direction": "benefit", "evidence_id": "__PRIMARY__",
                }],
            )
            engine.dispatch("record_calibration_outcome", {
                "case_id": q8a_id, "claim_id": "C1", "outcome": "replicated",
                "resolution_source": "external_evidence", "metric": "HR",
                "evidence_id": _register_calibration_fixture(engine, ws, "plong08"), "effect_record_id": "E_Q8A",
                "observed_estimate": 0.74, "observed_ci_low": 0.60, "observed_ci_high": 0.90,
                "reason": "Registry replication HR 0.74 confirms benefit.",
            })
            q8b_id, _, _ = _p2_adjudicate_case(
                engine, ws, tag="plong08-b", spec=spec,
                question="Does cohort Q8b lower mortality?",
                evidence_text="Cohort Q8b mortality HR = 0.80 (95% CI 0.65 to 0.98, p = 0.03).",
                draft="Cohort Q8b reduces mortality hazard (HR = 0.80, 95% CI 0.65 to 0.98).",
                evidence_kind="observation", eff_est="HR = 0.80", eff_unc="95% CI 0.65 to 0.98, p = 0.03",
                forecast_probability=0.60,
                effect_records=[{
                    "id": "E_Q8B", "endpoint": "Mortality", "endpoint_role": "primary", "metric": "HR",
                    "estimate": 0.80, "ci_low": 0.65, "ci_high": 0.98, "ci_level": 0.95, "p_value": 0.03,
                    "direction": "benefit", "evidence_id": "__PRIMARY__",
                }],
                reversal_triggers=[{
                    "id": "T_REP_REF", "description": "Refuted by replication", "kind": "replication_verdict",
                    "target_verdicts": ["supported"], "relations": ["refutes"], "target_verdict": "unsupported",
                }],
            )
            q8_down_id, _, _ = _p2_adjudicate_case(
                engine, ws, tag="plong08-down", spec=spec,
                question="Does trial Q8c refute Q8b?",
                evidence_text="Follow-up Q8c mortality HR = 1.15 (95% CI 1.02 to 1.39, p = 0.03).",
                draft="Follow-up Q8c finds increased mortality HR = 1.15 (95% CI 1.02 to 1.39), refuting Q8b.",
                evidence_kind="observation", eff_est="HR = 1.15", eff_unc="95% CI 1.02 to 1.39, p = 0.03",
                prior_case_ids=[q8b_id], case_relation="replication", forecast_probability=0.90,
                effect_records=[{
                    "id": "E_Q8C", "endpoint": "Mortality", "endpoint_role": "primary", "metric": "HR",
                    "estimate": 1.15, "ci_low": 1.02, "ci_high": 1.39, "p_value": 0.03,
                    "direction": "higher_better", "evidence_id": "__PRIMARY__",
                }],
                prior_claim_links=[{
                    "prior_case_id": q8b_id, "prior_claim_id": "C1", "relation": "refutes",
                    "triggered_reversal_id": "T_REP_REF",
                    "reason": "Independent follow-up Q8c refutes Q8b via T_REP_REF.",
                }],
            )
            rep = engine.get_calibration_report(domain="scientific")
            ver8 = engine.dispatch("verify", {"case_id": q8_down_id})
            event_chain_status = ver8["event_chain_status"]
            details = {
                "resolved_claim_count": rep["summary"]["resolved_claim_count"],
                "explicit_brier_score": rep["proper_scores"]["explicit_brier_score"],
                "ece": rep["proper_scores"]["ece"],
                "bin_count": len(rep["reliability_bins"]),
                "interval_evaluated_count": rep["interval_calibration"]["evaluated_count"],
                "interval_covered_count": rep["interval_calibration"]["covered_count"],
                "empirical_coverage_rate": rep["interval_calibration"]["empirical_coverage_rate"],
                "mean_absolute_z_drift": rep["interval_calibration"]["mean_absolute_z_drift"],
                "replication_count": rep["interval_calibration"]["replication_count"],
                "replication_point_containment_rate": rep["interval_calibration"]["replication_point_containment_rate"],
                "trigger_precision": rep["decision_calibration"]["trigger_calibration"]["trigger_precision"],
            }
            actual_outcome = "accepted"
    except Exception as exc:  # noqa: BLE001
        actual_error = getattr(exc, "code", type(exc).__name__)
        details["exception"] = str(exc)

    expected_outcome = spec["expected_gate_outcome"]
    expected_error = spec.get("expected_error_code")
    if code == "PLONG-01":
        passed = (
            actual_outcome == "accepted"
            and event_chain_status == "verified"
            and details.get("prior_standing") == "reversed"
            and details.get("current_standing") == "current"
            and details.get("cycle_detected") is False
        )
    elif code in ("PLONG-02", "PLONG-03", "PLONG-04", "PLONG-05"):
        passed = (
            actual_outcome == "rejected"
            and actual_error == expected_error
            and event_chain_status == "verified"
        )
    elif code == "PLONG-06":
        passed = (
            actual_outcome == "accepted"
            and event_chain_status == "verified"
            and details.get("against_fired") == 2
            and details.get("obs_fired") == 2
            and details.get("events_unchanged") is True
            and details.get("digest_unchanged") is True
            and details.get("recommended_verdict") == "unsupported"
        )
    elif code == "PLONG-07":
        passed = (
            actual_outcome == "accepted"
            and event_chain_status == "verified"
            and details.get("calibration_outcome_count") == 1
            and details.get("input_digest_preserved") is True
            and details.get("adjudication_digest_preserved") is True
            and details.get("export_preserved") is True
            and details.get("verify_status") == "pass"
        )
    elif code == "PLONG-08":
        brier = details.get("explicit_brier_score")
        ece = details.get("ece")
        passed = (
            actual_outcome == "accepted"
            and event_chain_status == "verified"
            and details.get("resolved_claim_count") == 2
            and isinstance(brier, float) and abs(brier - 0.20) < 1e-6
            and isinstance(ece, float) and abs(ece - 0.40) < 1e-6
            and details.get("bin_count") == 5
            and details.get("interval_evaluated_count") == 0
            and details.get("interval_covered_count") == 0
            and details.get("empirical_coverage_rate") is None
            and details.get("mean_absolute_z_drift") is None
            and details.get("replication_count") == 2
            and details.get("replication_point_containment_rate") == 0.5
            and details.get("trigger_precision") == 1.0
        )
    else:
        passed = False

    return {
        "case_code": code,
        "family": spec["family"],
        "scenario": spec["scenario"],
        "expected_gate_outcome": expected_outcome,
        "actual_gate_outcome": actual_outcome,
        "expected_error_code": expected_error,
        "actual_error_code": actual_error,
        "event_chain_status": event_chain_status,
        "details": details,
        "passed": passed,
    }


def run_p2_longitudinal_suite(suite_path: Path, work_root: Path | None = None) -> dict:
    suite = json.loads(suite_path.read_text(encoding="utf-8"))
    cleanup = False
    if work_root is None:
        tmp_base = ROOT / "artifacts" / "policy-test-tmp"
        tmp_base.mkdir(parents=True, exist_ok=True)
        work_root = Path(tempfile.mkdtemp(dir=tmp_base, prefix="stage0-p2-longitudinal-"))
        cleanup = True
    try:
        results = [
            evaluate_p2_longitudinal_case(case, work_root)
            for case in suite.get("p2_longitudinal_calibration", [])
        ]
    finally:
        if cleanup and work_root.exists():
            shutil.rmtree(work_root, ignore_errors=True)

    total = len(results)
    passed = sum(1 for r in results if r["passed"])
    positives = [r for r in results if r["expected_gate_outcome"] == "accepted"]
    pos_passed = sum(1 for r in positives if r["passed"])
    negatives = [r for r in results if r["expected_gate_outcome"] == "rejected"]
    neg_caught = sum(1 for r in negatives if r["passed"])
    event_chain_verified = sum(1 for r in results if r["event_chain_status"] == "verified")
    summary = {
        "total_cases": total,
        "passed_cases": passed,
        "positive_controls_total": len(positives),
        "positive_controls_passed": pos_passed,
        "negative_traps_total": len(negatives),
        "negative_traps_caught": neg_caught,
        "event_chain_verified_count": event_chain_verified,
        "pass_rate": round(passed / total, 4) if total else 0.0,
        "all_passed": total > 0 and passed == total and event_chain_verified == total,
    }
    return {
        "suite_version": suite["suite_version"],
        "summary": summary,
        "results": results,
    }

