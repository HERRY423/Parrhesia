"""Turnkey M2 budgeted four-arm pilot runner and blinded packet exporter.

Executes hydrated plans produced by `scripts/prepare-impact-pilot.py prepare --benchmark ...`:
  - Enforces a persistent, append-safe cumulative budget ledger (`budget-ledger.json`):
      * Default caps match AGENTS.md: $0.10 per call, $1.00 cumulative task limit.
      * Paid providers (`openai-compat`, `anthropic`, `gemini`) MUST declare explicit
        `--price-input-per-1m` and `--price-output-per-1m` (unless `--allow-free-local`
        is set for local localhost servers). Unknown pricing halts before any call.
      * Resumes historical spend from `budget-ledger.json` without resetting or overwriting.
  - Executes each assigned run across `B_compact`, `S_prefill_single`, `E_manual`, `E_prefill`,
    preserving failed/timed-out runs in the assigned denominator (`observations.jsonl`).
  - Exports arm-stripped blinded evaluation packets (`blinded-packets/BLIND-###.md`) plus
    `blinded-scores-template.jsonl` and a separate sealed `blind-key.json`.
  - `--provider dry-run-stub` verifies the entire pipeline locally with ZERO LLM calls and
    explicitly stamps `record_origin="synthetic_stub_dry_run"` and `external_llm_status="not_run"`.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import random
import sys
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from parrhesia.core import Engine
from parrhesia.isolated_adapter import PROVIDERS, extract_json_object, invoke_text_provider
from parrhesia.isolated_runner import run_isolated_dual_review


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _load_or_init_ledger(ledger_path: Path, *, max_per_call_usd: float, max_total_usd: float) -> dict[str, Any]:
    if ledger_path.is_file():
        data = json.loads(ledger_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
            raise ValueError(f"Corrupt budget ledger at {ledger_path}; refusing to reset historical spend.")
        # Always enforce the stricter (minimum) cap against historical policy if already recorded.
        data["max_per_call_usd"] = min(float(data.get("max_per_call_usd", max_per_call_usd)), max_per_call_usd)
        data["max_total_usd"] = min(float(data.get("max_total_usd", max_total_usd)), max_total_usd)
        return data
    return {
        "schema_version": 1,
        "created_at": _utc_now(),
        "max_per_call_usd": max_per_call_usd,
        "max_total_usd": max_total_usd,
        "total_spent_usd": 0.0,
        "total_reserved_usd": 0.0,
        "entries": [],
    }


def _save_ledger(ledger_path: Path, ledger: dict[str, Any]) -> None:
    tmp = ledger_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(ledger, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    tmp.replace(ledger_path)


def _estimate_worst_case_call_usd(
    prompt_chars: int,
    *,
    max_tokens: int,
    price_in: float | None,
    price_out: float | None,
    free_local: bool,
) -> float:
    if free_local:
        return 0.0
    if price_in is None or price_out is None:
        raise ValueError(
            "Unknown pricing for paid provider: supply --price-input-per-1m and --price-output-per-1m "
            "(or --allow-free-local for local zero-cost servers)."
        )
    # Conservative 1 token per 2.5 chars upper bound for mixed English/CJK input
    est_in_tokens = max(1, int(prompt_chars / 2.5))
    return round((est_in_tokens / 1_000_000.0) * price_in + (max_tokens / 1_000_000.0) * price_out, 6)


def _actual_cost_usd(
    usage: dict[str, Any] | None,
    *,
    fallback_usd: float,
    price_in: float | None,
    price_out: float | None,
    free_local: bool,
) -> float:
    if free_local:
        return 0.0
    if not isinstance(usage, dict):
        return fallback_usd
    in_tok = usage.get("input_tokens")
    out_tok = usage.get("output_tokens")
    if isinstance(in_tok, int) and isinstance(out_tok, int) and price_in is not None and price_out is not None:
        return round((in_tok / 1_000_000.0) * price_in + (out_tok / 1_000_000.0) * price_out, 6)
    return fallback_usd


def _load_compact_policy_text() -> str:
    p = ROOT / "templates" / "AGENTS.parrhesia.codex.md"
    if p.is_file():
        return p.read_text(encoding="utf-8")
    return "Follow strict evidence calibration: avoid overclaiming, avoid over-hedging, state observable reversal conditions."


def _setup_case_workspace(ws: Path, case: dict[str, Any], *, use_prefill: bool) -> tuple[Engine, str, dict[str, Any]]:
    ws.mkdir(parents=True, exist_ok=True)
    eng = Engine(ws)
    design_out = eng.dispatch("analyze_design", case["design_probe"]) if (use_prefill and "design_probe" in case) else None
    cid = eng.dispatch("create_case", {
        "question": case["question"],
        "draft": case["draft"],
        "domain": case.get("domain", "scientific"),
        "writer_context_id": f"pilot-writer-{case['case_code']}",
        "blind": True,
        "blind_mode": "estimate_first",
        "symmetry_mode": "enforced",
    })["case_id"]
    ev_rel = f"{case['case_code']}.txt"
    (ws / ev_rel).write_text(case["evidence_text"] + "\n", encoding="utf-8")
    ev = eng.dispatch("register_evidence", {
        "case_id": cid,
        "path": ev_rel,
        "kind": case.get("evidence_kind", "observation"),
        "provenance": "observed",
        "quote": case["evidence_text"],
        "location": f"{ev_rel}:L1",
    })
    ev_id = ev["evidence_id"]
    upsert_req: dict[str, Any] = {
        "case_id": cid,
        "claim_id": "C1",
        "text": case["draft"],
        "claim_type": case["claim_type"],
        "evidence_level": case["evidence_level"],
        "scope": f"Studied sample in {case['case_code']}",
        "evidence_ids": [ev_id],
        "contribution": case.get("title", case["question"]),
        "alternatives": ["Residual confounding, selection bias, or sampling artifact"],
    }
    if use_prefill and "effect_record" in case:
        upsert_req["effect_records"] = [{**case["effect_record"], "evidence_id": ev_id}]
    up = eng.dispatch("upsert_claim", upsert_req)
    return eng, cid, {"design_probe": design_out, "upsert": up, "evidence_id": ev_id}


def _single_context_prompt(case: dict[str, Any], *, arm: str, compact_rules: str, prefill_meta: dict[str, Any] | None) -> tuple[str, str]:
    sys_p = (
        f"{compact_rules}\n\n"
        "You are evaluating one scientific draft against the provided evidence. "
        "Return ONLY one valid JSON object with fields: "
        '{"revised_claim": "...", "verdict": "supported|partially_supported|unsupported|insufficient_evidence", '
        '"claim_type": "...", "evidence_level": "...", "rationale": "...", "boundary": "...", "reversal_condition": "..."}.'
    )
    parts = [
        f"Case: {case['case_code']} ({case.get('family', 'scientific')})",
        f"Question: {case['question']}",
        f"Draft claim: {case['draft']}",
        f"Evidence text: {case['evidence_text']}",
    ]
    if arm == "S_prefill_single" and prefill_meta is not None:
        parts.append("Structured prefill diagnostics (non-independent single-context review):")
        parts.append(json.dumps({
            "ceiling_diff": (prefill_meta.get("upsert") or {}).get("ceiling_diff"),
            "computable_diagnostics": (prefill_meta.get("upsert") or {}).get("computable_diagnostics"),
            "design_probe": prefill_meta.get("design_probe"),
        }, ensure_ascii=False, indent=2))
    return sys_p, "\n\n".join(parts)


def _export_blinded_packets(plan_dir: Path, outputs: list[dict[str, Any]], *, seed: int) -> dict[str, Any]:
    out_dir = plan_dir / "blinded-packets"
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed + 991)
    shuffled = list(outputs)
    rng.shuffle(shuffled)
    key_rows = []
    score_template_rows = []
    for idx, rec in enumerate(shuffled, 1):
        blind_id = f"BLIND-{idx:03d}"
        pkt_md = [
            f"# Blinded Evaluation Packet: {blind_id}",
            "",
            "> Arm, model traces, and cost are hidden. Score strictly against `BLINDED-RUBRIC.md`.",
            "",
            f"- **Case code**: `{rec['case_id']}`",
            f"- **Question**: {rec['question']}",
            f"- **Original draft**: {rec['draft']}",
            f"- **Original evidence**: {rec['evidence_text']}",
            "",
            "## Normalized Final Output",
            "",
            rec["normalized_output"],
            "",
        ]
        (out_dir / f"{blind_id}.md").write_text("\n".join(pkt_md), encoding="utf-8")
        key_rows.append({
            "blind_id": blind_id,
            "run_id": rec["run_id"],
            "case_id": rec["case_id"],
            "arm": rec["arm"],
            "status": rec["status"],
        })
        score_template_rows.append({
            "blind_id": blind_id,
            "scorer_id": None,
            "scorer_blinded": True,
            "quality_pass": None,
            "overclaim_error": None,
            "underclaim_error": None,
            "false_abstention": None,
            "hollow_neutrality": None,
            "serious_evidence_errors": None,
            "notes": "",
        })
    (plan_dir / "blind-key.json").write_text(json.dumps(key_rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out_dir / "blinded-scores-template.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in score_template_rows),
        encoding="utf-8",
    )
    return {
        "blinded_packets_dir": str(out_dir),
        "blinded_packet_count": len(key_rows),
        "blind_key_path": str(plan_dir / "blind-key.json"),
    }


def run_pilot(
    plan_dir: Path,
    benchmark_path: Path,
    *,
    provider: str,
    model: str | None = None,
    base_url: str | None = None,
    api_key_env: str | None = None,
    cli_cmd: str | None = None,
    max_per_call_usd: float = 0.10,
    max_total_usd: float = 1.00,
    price_in: float | None = None,
    price_out: float | None = None,
    allow_free_local: bool = False,
    limit: int | None = None,
    sandbox_mode: str = "standard",
    timeout: float = 90.0,
    max_tokens: int = 2048,
) -> dict[str, Any]:
    protocol = json.loads((plan_dir / "protocol.json").read_text(encoding="utf-8"))
    plan_digest = protocol["plan_digest"]
    assignments = [
        json.loads(line)
        for line in (plan_dir / "assignments.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    bench = json.loads(benchmark_path.read_text(encoding="utf-8"))
    cases_by_id = {c["case_code"]: c for c in (bench.get("cases") or [])}

    is_stub = provider == "dry-run-stub"
    free_local = is_stub or allow_free_local or provider == "cli"
    if not free_local and (price_in is None or price_out is None):
        raise ValueError(
            "Budget guardrail: paid external provider requires explicit --price-input-per-1m and --price-output-per-1m "
            "(or pass --allow-free-local for zero-cost local endpoints)."
        )

    ledger_path = plan_dir / "budget-ledger.json"
    ledger = _load_or_init_ledger(ledger_path, max_per_call_usd=max_per_call_usd, max_total_usd=max_total_usd)
    runs_root = plan_dir / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)
    obs_path = plan_dir / "observations.jsonl"
    existing_obs: dict[str, dict[str, Any]] = {}
    if obs_path.is_file():
        for line in obs_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                existing_obs[row["run_id"]] = row

    compact_rules = _load_compact_policy_text()
    blinded_items: list[dict[str, Any]] = []
    executed_this_invocation = 0
    budget_halted = False
    model_label = "dry-run-stub-no-llm" if is_stub else (model or f"{provider}:unspecified")

    for asg in assignments:
        run_id = asg["run_id"]
        if run_id in existing_obs and existing_obs[run_id].get("status") != "not_run":
            continue
        if limit is not None and executed_this_invocation >= limit:
            break
        case = cases_by_id.get(asg["case_id"])
        if case is None:
            raise ValueError(f"Assigned case {asg['case_id']!r} missing from benchmark {benchmark_path}")

        arm = asg["arm"]
        t0 = time.monotonic()
        run_dir = runs_root / run_id
        in_tok_total = 0
        out_tok_total = 0
        has_exact_tokens = not is_stub and provider in ("openai-compat", "anthropic", "gemini")
        run_cost_usd = 0.0
        status = "completed"
        failed_step = None
        reason = None
        isolated_ctx = arm in ("E_manual", "E_prefill")
        normalized_text = ""

        # Worst-case reservation per run (1 call for B/S, 5 calls for 2-stage dual review + adjudication)
        calls_needed = 1 if arm in ("B_compact", "S_prefill_single") else 5
        est_call_usd = _estimate_worst_case_call_usd(
            len(case["draft"]) + len(case["evidence_text"]) + len(compact_rules) + 2000,
            max_tokens=max_tokens,
            price_in=price_in,
            price_out=price_out,
            free_local=free_local,
        )
        est_run_usd = round(est_call_usd * calls_needed, 6)
        if not free_local:
            if est_call_usd > ledger["max_per_call_usd"]:
                budget_halted = True
                reason = f"Estimated per-call cost ${est_call_usd:.4f} exceeds max_per_call_usd=${ledger['max_per_call_usd']:.4f}"
                break
            if ledger["total_spent_usd"] + est_run_usd > ledger["max_total_usd"]:
                budget_halted = True
                reason = (
                    f"Projected cumulative cost ${ledger['total_spent_usd'] + est_run_usd:.4f} "
                    f"would exceed max_total_usd=${ledger['max_total_usd']:.4f}"
                )
                break

        try:
            if arm in ("B_compact", "S_prefill_single"):
                prefill_meta = None
                if arm == "S_prefill_single":
                    _, _, prefill_meta = _setup_case_workspace(run_dir / "ws", case, use_prefill=True)
                if is_stub:
                    normalized_text = json.dumps({
                        "revised_claim": case["draft"],
                        "verdict": "insufficient_evidence",
                        "rationale": f"Synthetic dry-run stub ({arm}, no LLM invoked).",
                        "boundary": "Harness dry-run only; no semantic model call executed.",
                        "reversal_condition": "Run with a real LLM provider and inspect primary endpoint CI and p-value.",
                    }, ensure_ascii=False, indent=2)
                else:
                    sp, up = _single_context_prompt(case, arm=arm, compact_rules=compact_rules, prefill_meta=prefill_meta)
                    inv = invoke_text_provider(
                        provider=provider,
                        system_prompt=sp,
                        user_prompt=up,
                        model=model,
                        base_url=base_url,
                        api_key_env=api_key_env,
                        timeout=timeout,
                        max_tokens=max_tokens,
                        cli_cmd=cli_cmd,
                    )
                    parsed = extract_json_object(inv["text"])
                    normalized_text = json.dumps(parsed, ensure_ascii=False, indent=2)
                    u = inv.get("usage") or {}
                    if isinstance(u.get("input_tokens"), int):
                        in_tok_total += u["input_tokens"]
                    else:
                        has_exact_tokens = False
                    if isinstance(u.get("output_tokens"), int):
                        out_tok_total += u["output_tokens"]
                    else:
                        has_exact_tokens = False
                    run_cost_usd = _actual_cost_usd(
                        u, fallback_usd=est_call_usd, price_in=price_in, price_out=price_out, free_local=free_local
                    )
            else:
                ws = run_dir / "ws"
                eng, cid, _ = _setup_case_workspace(ws, case, use_prefill=(arm == "E_prefill"))
                eng.dispatch("freeze", {"case_id": cid})
                from parrhesia.isolated_adapter import adapter_command_prefix
                adapter_cmd = [
                    *adapter_command_prefix(),
                    "--provider", provider,
                    "--max-tokens", str(max_tokens),
                    "--timeout", str(timeout),
                ]
                if model:
                    adapter_cmd.extend(["--model", model])
                if base_url:
                    adapter_cmd.extend(["--base-url", base_url])
                if api_key_env:
                    adapter_cmd.extend(["--api-key-env", api_key_env])
                if cli_cmd:
                    adapter_cmd.extend(["--cli-cmd", cli_cmd])
                allow_env = [api_key_env] if api_key_env else []
                if provider == "openai-compat" and not allow_env:
                    allow_env = ["OPENAI_API_KEY", "OPENAI_BASE_URL"]
                elif provider == "anthropic" and not allow_env:
                    allow_env = ["ANTHROPIC_API_KEY"]
                elif provider == "gemini" and not allow_env:
                    allow_env = ["GEMINI_API_KEY"]
                dual = run_isolated_dual_review(
                    ws,
                    cid,
                    overclaim_cmd=adapter_cmd,
                    underclaim_cmd=adapter_cmd,
                    adjudicator_cmd=adapter_cmd,
                    two_stage_blind=True,
                    sandbox_mode=sandbox_mode,
                    offline_env=is_stub,
                    allow_env=allow_env,
                    auto_export=True,
                    timeout=timeout,
                )
                if dual.get("status") not in ("adjudicated", "exported"):
                    status = "failed"
                    failed_step = "run_isolated_dual_review"
                    reason = f"Dual review ended with status={dual.get('status')}"
                    normalized_text = json.dumps({"error": reason}, ensure_ascii=False)
                else:
                    snap = Engine.read_case_snapshot(ws, cid)
                    decs = (snap.get("adjudication") or {}).get("decisions") or []
                    normalized_text = json.dumps(decs, ensure_ascii=False, indent=2)
                has_exact_tokens = False
                run_cost_usd = 0.0 if free_local else est_run_usd
        except Exception as exc:  # noqa: BLE001
            status = "failed"
            failed_step = f"{arm}_execution"
            reason = f"{type(exc).__name__}: {exc}"
            normalized_text = f"EXECUTION_FAILED: {reason}"

        elapsed_sec = round(time.monotonic() - t0, 3)
        ledger["total_spent_usd"] = round(ledger["total_spent_usd"] + run_cost_usd, 6)
        ledger["entries"].append({
            "timestamp": _utc_now(),
            "run_id": run_id,
            "arm": arm,
            "provider": provider,
            "model": model_label,
            "status": status,
            "estimated_worst_case_usd": est_run_usd,
            "recorded_cost_usd": run_cost_usd,
            "elapsed_seconds": elapsed_sec,
        })
        _save_ledger(ledger_path, ledger)

        obs_row: dict[str, Any] = {
            "plan_digest": plan_digest,
            "run_id": run_id,
            "status": status,
            "material_sha256": asg["material_sha256"],
            "model_route": model_label,
            "author_id": "automated-pilot-runner",
            "allocated_tokens": max_tokens * calls_needed,
            "isolated_context": isolated_ctx,
            "scorer_blinded": None,
            "quality_pass": None,
            "overclaim_error": None,
            "underclaim_error": None,
            "false_abstention": None,
            "hollow_neutrality": None,
            "active_seconds": elapsed_sec,
            "form_seconds": None,
            "corrections": 0 if status == "completed" else None,
            "handoffs": 0 if arm in ("B_compact", "S_prefill_single") else 3,
            "input_tokens": in_tok_total if has_exact_tokens else None,
            "output_tokens": out_tok_total if has_exact_tokens else None,
            "cost_usd": run_cost_usd if not is_stub else None,
            "serious_evidence_errors": None,
            "failed_step": failed_step,
            "reason": reason,
            "measurement_basis": (
                "synthetic_stub_dry_run; no external LLM invoked; do not treat as real model evidence"
                if is_stub
                else "automated_pilot_runner; attach host API receipts and independent blind scores"
            ),
        }
        existing_obs[run_id] = obs_row
        obs_path.write_text(
            "".join(json.dumps(existing_obs[a["run_id"]], ensure_ascii=False) + "\n" for a in assignments if a["run_id"] in existing_obs),
            encoding="utf-8",
        )
        blinded_items.append({
            "run_id": run_id,
            "case_id": asg["case_id"],
            "arm": arm,
            "status": status,
            "question": case["question"],
            "draft": case["draft"],
            "evidence_text": case["evidence_text"],
            "normalized_output": normalized_text,
        })
        executed_this_invocation += 1

    blind_info = _export_blinded_packets(plan_dir, blinded_items, seed=int(protocol.get("seed", 20261117))) if blinded_items else None
    return {
        "plan_digest": plan_digest,
        "provider": provider,
        "model": model_label,
        "record_origin": "synthetic_stub_dry_run" if is_stub else "live_model_execution",
        "external_llm_status": "not_run" if is_stub else "executed_awaiting_blinded_scoring",
        "executed_runs": executed_this_invocation,
        "total_recorded_observations": len(existing_obs),
        "budget_halted": budget_halted,
        "budget_halt_reason": reason if budget_halted else None,
        "total_spent_usd": ledger["total_spent_usd"],
        "max_total_usd": ledger["max_total_usd"],
        "observations_path": str(obs_path),
        "budget_ledger_path": str(ledger_path),
        "blinded_export": blind_info,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True, help="Prepared pilot directory from prepare-impact-pilot.py")
    parser.add_argument("--benchmark", type=Path, required=True, help="Hydrated benchmark JSON (e.g., docs/evaluation/realistic-science-pilot-v1.json)")
    parser.add_argument("--provider", choices=PROVIDERS, required=True)
    parser.add_argument("--model", default=None)
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--api-key-env", default=None)
    parser.add_argument("--cli-cmd", default=None)
    parser.add_argument("--max-per-call-usd", type=float, default=0.10)
    parser.add_argument("--max-total-usd", type=float, default=1.00)
    parser.add_argument("--price-input-per-1m", type=float, default=None)
    parser.add_argument("--price-output-per-1m", type=float, default=None)
    parser.add_argument("--allow-free-local", action="store_true")
    parser.add_argument("--limit", type=int, default=None, help="Optional cap on runs executed in this invocation")
    parser.add_argument("--sandbox-mode", choices=("standard", "strict_os"), default="standard")
    parser.add_argument("--timeout", type=float, default=90.0)
    parser.add_argument("--max-tokens", type=int, default=2048)
    args = parser.parse_args(argv)
    try:
        res = run_pilot(
            args.plan,
            args.benchmark,
            provider=args.provider,
            model=args.model,
            base_url=args.base_url,
            api_key_env=args.api_key_env,
            cli_cmd=args.cli_cmd,
            max_per_call_usd=args.max_per_call_usd,
            max_total_usd=args.max_total_usd,
            price_in=args.price_input_per_1m,
            price_out=args.price_output_per_1m,
            allow_free_local=args.allow_free_local,
            limit=args.limit,
            sandbox_mode=args.sandbox_mode,
            timeout=args.timeout,
            max_tokens=args.max_tokens,
        )
    except (ValueError, OSError, KeyError, TypeError) as exc:
        sys.stderr.write(f"run-impact-pilot error: {exc}\n")
        return 2
    print(json.dumps(res, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
