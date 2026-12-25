"""M1 Host Acceptance verification harness (local CLI, MCP stdio, manifests, and isolated dual-review).

Honest evidence boundary:
  - Verifies local CLI/MCP stdio execution, OS sandbox enforcement, manifest coherence,
    and two-stage blind isolated dual-review wiring using the built-in dry-run-stub adapter.
  - Explicitly distinguishes `local_cli_mcp_acceptance` from `interactive_gui_host_acceptance`
    and `external_llm_status="not_run"`.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from parrhesia import __version__
from parrhesia.core import Engine
from parrhesia.doctor import run_doctor
from parrhesia.isolated_runner import _detect_os_sandbox_backend, run_isolated_dual_review


def _check_manifests() -> dict[str, Any]:
    paths = [
        "plugin.json",
        "mcp.json",
        ".codex-plugin/plugin.json",
        ".claude-plugin/plugin.json",
        ".claude-plugin/marketplace.json",
        ".antigravity-plugin/plugin.json",
        ".agents/plugins/marketplace.json",
    ]
    found: dict[str, Any] = {}
    all_ok = True
    for rel in paths:
        p = ROOT / rel
        if not p.is_file():
            found[rel] = {"exists": False}
            all_ok = False
            continue
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
            found[rel] = {"exists": True, "valid_json": True, "version": doc.get("version")}
        except Exception as exc:  # noqa: BLE001
            found[rel] = {"exists": True, "valid_json": False, "error": str(exc)}
            all_ok = False
    return {"passed": all_ok, "manifests": found}


def _check_mcp_roundtrip() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="parrhesia-m1-mcp-") as tmp:
        ws = Path(tmp)
        (ws / "ev.txt").write_text(
            "Phase 3 RCT (N=400): primary mortality HR = 0.74 (95% CI 0.59 to 0.93, p = 0.009).\n",
            encoding="utf-8",
        )
        msgs_in = [
            {
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-11-25", "clientInfo": {"name": "m1-acceptance", "version": "1"}, "capabilities": {}},
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "parrhesia_create_case", "arguments": {
                    "question": "Does treatment T reduce mortality?",
                    "draft": "Treatment T reduces mortality (HR 0.74).",
                    "domain": "scientific",
                    "writer_context_id": "m1-writer",
                    "blind": True,
                    "blind_mode": "estimate_first",
                }},
            },
        ]
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "parrhesia", "serve", "--workspace", str(ws)],
            input="\n".join(json.dumps(m) for m in msgs_in) + "\n",
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20, check=False,
        )
        if proc.returncode != 0:
            return {"passed": False, "error": proc.stderr[:400]}
        out = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        tools = (out[1].get("result") or {}).get("tools") or []
        create_res = out[2].get("result") or {}
        case_id = (create_res.get("structuredContent") or {}).get("case_id")
        return {
            "passed": bool(len(tools) == 28 and case_id and not create_res.get("isError")),
            "tool_count": len(tools),
            "case_created": bool(case_id),
        }


def _check_isolated_dual_review() -> dict[str, Any]:
    backend = _detect_os_sandbox_backend()
    sandbox_mode = "strict_os" if backend is not None else "standard"
    with tempfile.TemporaryDirectory(prefix="parrhesia-m1-dual-") as tmp:
        ws = Path(tmp)
        (ws / "cohort.txt").write_text(
            "Observational cohort (N=300): adjusted HR = 0.82 (95% CI 0.69 to 0.98, p = 0.03).\n",
            encoding="utf-8",
        )
        eng = Engine(ws)
        cid = eng.dispatch("create_case", {
            "question": "Does exposure E reduce relapse?",
            "draft": "Exposure E is associated with lower relapse.",
            "domain": "scientific",
            "writer_context_id": "m1-dual-writer",
            "blind": True,
            "blind_mode": "estimate_first",
        })["case_id"]
        ev_id = eng.dispatch("register_evidence", {
            "case_id": cid, "path": "cohort.txt", "kind": "observation", "provenance": "observed",
            "quote": "Observational cohort (N=300): adjusted HR = 0.82 (95% CI 0.69 to 0.98, p = 0.03).",
            "location": "cohort.txt:L1",
        })["evidence_id"]
        eng.dispatch("upsert_claim", {
            "case_id": cid, "claim_id": "C1",
            "text": "Exposure E is associated with lower relapse.",
            "claim_type": "association", "evidence_level": "adjusted",
            "scope": "Studied observational cohort (N=300)",
            "evidence_ids": [ev_id],
            "contribution": "Adjusted association signal",
            "alternatives": ["Residual unmeasured confounding"],
        })
        eng.dispatch("freeze", {"case_id": cid})
        from parrhesia.isolated_adapter import adapter_command_prefix
        adapter_cmd = [*adapter_command_prefix(), "--provider", "dry-run-stub"]
        res = run_isolated_dual_review(
            ws, cid,
            overclaim_cmd=adapter_cmd,
            underclaim_cmd=adapter_cmd,
            adjudicator_cmd=adapter_cmd,
            two_stage_blind=True,
            sandbox_mode=sandbox_mode,
            offline_env=True,
            auto_export=True,
            timeout=30.0,
        )
        export_path = ((res.get("export") or {}).get("path"))
        md_ok = bool(export_path and Path(export_path).is_file() and "## Executive summary (1-page decision card)" in Path(export_path).read_text(encoding="utf-8"))
        return {
            "passed": res.get("status") == "exported" and md_ok,
            "status": res.get("status"),
            "sandbox_mode_tested": sandbox_mode,
            "os_sandbox_backend": backend,
            "two_stage_blind": True,
            "markdown_executive_summary_present": md_ok,
            "isolation_audit_summary": res.get("isolation_audit_summary"),
        }


def run_host_acceptance() -> dict[str, Any]:
    doc = run_doctor(check_mcp=True)
    manifests = _check_manifests()
    mcp_rt = _check_mcp_roundtrip()
    dual = _check_isolated_dual_review()
    passed = (
        doc["status"] != "fail"
        and manifests["passed"]
        and mcp_rt["passed"]
        and dual["passed"]
    )
    return {
        "parrhesia_version": __version__,
        "executed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "python": platform.python_version(),
        },
        "local_cli_mcp_acceptance": "passed" if passed else "failed",
        "interactive_gui_host_acceptance": "not_run",
        "external_llm_status": "not_run",
        "user_impact": "not_run",
        "checks": {
            "doctor": doc,
            "manifests": manifests,
            "mcp_stdio_roundtrip": mcp_rt,
            "isolated_dual_review_stub": dual,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=None, help="Optional JSON receipt output path")
    args = parser.parse_args(argv)
    report = run_host_acceptance()
    raw = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(raw, encoding="utf-8")
    sys.stdout.write(raw)
    return 0 if report["local_cli_mcp_acceptance"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
