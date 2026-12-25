"""Regression tests for Phase 1 (adapter, doctor, 1-page reports) and Phase 2 (M1/M2 pilot harness & public cases)."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from parrhesia.core import Engine
from parrhesia.doctor import format_doctor_text, run_doctor
from parrhesia.isolated_adapter import (
    adapter_command_prefix,
    extract_json_object,
    invoke_text_provider,
)
from parrhesia.isolated_runner import _detect_os_sandbox_backend, run_isolated_dual_review
from parrhesia.report import render_case_report


def _load_script(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class Phase1AndPhase2ProductTests(unittest.TestCase):
    # ------------------------------------------------------------------
    # Phase 1: doctor (read-only), built-in isolated-adapter, 1-page reports
    # ------------------------------------------------------------------
    def test_doctor_is_read_only_and_checks_mcp_wire_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "fresh_ws"
            ws.mkdir()
            res = run_doctor(ws, check_mcp=True)
            self.assertTrue(res["read_only"])
            self.assertIn(res["status"], ("ok", "warn"))
            # Doctor must never initialize .parrhesia/ on an empty workspace
            self.assertFalse((ws / ".parrhesia").exists())
            self.assertFalse(res["checks"]["workspace"]["initialized"])
            self.assertEqual(res["checks"]["mcp_stdio"]["tool_count"], 28)
            self.assertLessEqual(res["checks"]["mcp_stdio"]["full_profile_wire_bytes"], 82_000)
            txt = format_doctor_text(res)
            self.assertIn("Parrhesia doctor", txt)

            # Initialize workspace and re-run doctor via CLI --json
            Engine(ws)
            cli_run = subprocess.run(
                [sys.executable, "-X", "utf8", "-m", "parrhesia", "doctor", "--workspace", str(ws), "--json", "--skip-mcp"],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=20, check=False,
            )
            self.assertEqual(cli_run.returncode, 0, cli_run.stderr)
            parsed = json.loads(cli_run.stdout)
            self.assertTrue(parsed["checks"]["workspace"]["initialized"])
            self.assertEqual(parsed["checks"]["workspace"]["schema_user_version"], 3)

    def test_built_in_isolated_adapter_two_stage_blind_and_providers(self):
        # 1. JSON extraction handles fenced markdown output
        fenced = "Here is the review:\n```json\n{\"ok\": true, \"n\": 2}\n```\nDone."
        self.assertEqual(extract_json_object(fenced), {"ok": True, "n": 2})

        # 2. Mocked openai-compat HTTP invocation returns text + usage cleanly
        fake_resp = {
            "model": "mock-gpt-test",
            "choices": [{"message": {"content": '{"status":"ok"}'}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 45},
        }
        with patch("parrhesia.isolated_adapter._http_post_json", return_value=fake_resp):
            inv = invoke_text_provider(
                provider="openai-compat",
                system_prompt="sys",
                user_prompt="usr",
                model="mock-gpt-test",
                base_url="http://127.0.0.1:9999/v1",
            )
            self.assertEqual(inv["model"], "mock-gpt-test")
            self.assertEqual(inv["usage"], {"input_tokens": 120, "output_tokens": 45})
            self.assertEqual(extract_json_object(inv["text"]), {"status": "ok"})

        # 3. CLI provider mode works via {prompt_file} (including Windows quoted path splitting)
        from parrhesia.isolated_adapter import _split_cli_cmd
        win_tokens = _split_cli_cmd(r'"C:\Python311\python.exe" "D:\work\mock_cli.py" "{prompt_file}"', is_windows=True)
        self.assertEqual(win_tokens, [r"C:\Python311\python.exe", r"D:\work\mock_cli.py", "{prompt_file}"])
        with tempfile.TemporaryDirectory() as tmp:
            echo_cli = Path(tmp) / "mock_cli.py"
            echo_cli.write_text(
                "import json, sys\n"
                "from pathlib import Path\n"
                "txt = Path(sys.argv[1]).read_text(encoding='utf-8')\n"
                "print(json.dumps({'chars': len(txt)}))\n",
                encoding="utf-8",
            )
            cmd_str = f'"{sys.executable}" "{echo_cli}" "{{prompt_file}}"'
            cli_inv = invoke_text_provider(
                provider="cli", system_prompt="S", user_prompt="U", cli_cmd=cmd_str
            )
            self.assertGreater(extract_json_object(cli_inv["text"])["chars"], 0)

        # 4. End-to-end two-stage blind dual review + adjudication + export + bilingual HTML report
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "cohort.txt").write_text(
                "Observational cohort (N=300): adjusted HR = 0.82 (95% CI 0.69 to 0.98, p = 0.03).\n",
                encoding="utf-8",
            )
            eng = Engine(ws)
            cid = eng.dispatch("create_case", {
                "question": "Does exposure E reduce relapse?",
                "draft": "Exposure E is associated with lower relapse.",
                "domain": "scientific",
                "writer_context_id": "writer-p1",
                "blind": True,
                "blind_mode": "estimate_first",
                "symmetry_mode": "enforced",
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
            backend = _detect_os_sandbox_backend()
            cmd = [*adapter_command_prefix(), "--provider", "dry-run-stub"]
            res = run_isolated_dual_review(
                ws, cid,
                overclaim_cmd=cmd,
                underclaim_cmd=cmd,
                adjudicator_cmd=cmd,
                two_stage_blind=True,
                sandbox_mode="strict_os" if backend else "standard",
                offline_env=True,
                auto_export=True,
                timeout=30.0,
            )
            self.assertEqual(res["status"], "exported", msg=res)
            md_text = Path(res["export"]["path"]).read_text(encoding="utf-8")
            self.assertIn("## Executive summary (1-page decision card)", md_text)
            self.assertIn("<details><summary>Structured audit appendix (C1)</summary>", md_text)
            self.assertNotIn("changed Grok behavior", md_text)

            # Render English and Chinese offline HTML reports and check unsupported filter + summary card
            en_info = render_case_report(ws, cid, "reports/review-en.html", lang="en")
            en_html = Path(en_info["path"]).read_text(encoding="utf-8")
            self.assertIn('<html lang="en">', en_html)
            self.assertIn("1-Page Decision Summary", en_html)
            self.assertIn('data-filter="unsupported"', en_html)
            self.assertNotIn("Grok", en_html)

            zh_info = render_case_report(ws, cid, "reports/review-zh.html", lang="zh")
            zh_html = Path(zh_info["path"]).read_text(encoding="utf-8")
            self.assertIn('<html lang="zh-CN">', zh_html)
            self.assertIn("1 页核心裁决摘要", zh_html)
            self.assertIn('data-filter="unsupported"', zh_html)
            self.assertNotIn("Grok", zh_html)

    # ------------------------------------------------------------------
    # Phase 2: M2 decision_gate, persistent budget ledger, blinded packets, M1 & public cases
    # ------------------------------------------------------------------
    def test_m2_decision_gate_branches_and_budget_guardrails(self):
        pilot_prep = _load_script("prepare_impact_pilot_p2", "scripts/prepare-impact-pilot.py")
        pilot_run = _load_script("run_impact_pilot_p2", "scripts/run-impact-pilot.py")
        bench_path = ROOT / "docs" / "evaluation" / "public-disputed-cases-v1.json"

        with tempfile.TemporaryDirectory() as tmp:
            plan = Path(tmp) / "pilot"
            prepared = pilot_prep.prepare(plan, benchmark=bench_path)
            plan_digest = prepared["plan_digest"]
            assignments = [json.loads(s) for s in (plan / "assignments.jsonl").read_text(encoding="utf-8").splitlines() if s.strip()]

            # 1. Fail-closed budget guardrail: paid provider without explicit pricing must refuse before calling
            with self.assertRaisesRegex(ValueError, "price-input-per-1m"):
                pilot_run.run_pilot(plan, bench_path, provider="openai-compat", model="gpt-4.1-mini")

            # 2. Cumulative budget cap enforcement & ledger persistence across invocations
            ledger_path = plan / "budget-ledger.json"
            ledger_path.write_text(json.dumps({
                "schema_version": 1,
                "created_at": "2026-12-25T00:00:00+00:00",
                "max_per_call_usd": 0.10,
                "max_total_usd": 0.01,
                "total_spent_usd": 0.0099,
                "total_reserved_usd": 0.0,
                "entries": [],
            }), encoding="utf-8")
            capped = pilot_run.run_pilot(
                plan, bench_path, provider="openai-compat", model="gpt-4.1-mini",
                price_in=1.0, price_out=4.0, max_total_usd=1.00, limit=1,
            )
            self.assertTrue(capped["budget_halted"])
            self.assertEqual(capped["executed_runs"], 0)
            self.assertAlmostEqual(capped["total_spent_usd"], 0.0099, places=4)
            # Clean ledger for stub dry-run
            ledger_path.unlink()

            # 3. End-to-end dry-run-stub execution produces valid observations + arm-stripped blinded packets
            stub_res = pilot_run.run_pilot(plan, bench_path, provider="dry-run-stub", limit=4)
            self.assertEqual(stub_res["record_origin"], "synthetic_stub_dry_run")
            self.assertEqual(stub_res["external_llm_status"], "not_run")
            self.assertEqual(stub_res["executed_runs"], 4)
            blind_dir = Path(stub_res["blinded_export"]["blinded_packets_dir"])
            pkt1 = (blind_dir / "BLIND-001.md").read_text(encoding="utf-8")
            for arm_name in ("B_compact", "S_prefill_single", "E_manual", "E_prefill"):
                self.assertNotIn(f"**Arm**: {arm_name}", pkt1)
            obs_summary = pilot_prep.summarize(plan, Path(stub_res["observations_path"]))
            self.assertEqual(obs_summary["decision_gate"]["status"], "incomplete_blinded_scoring")

            # 4. Automated M2 decision_gate verdict branches on blinded observations
            def _make_obs(pass_by_arm: dict[str, list[bool]], sec_by_arm: dict[str, float], err_by_arm: dict[str, int] | None = None):
                err_by_arm = err_by_arm or {}
                idx_by_arm = {a: 0 for a in pilot_prep.ARMS}
                rows = []
                for asg in assignments:
                    arm = asg["arm"]
                    k = idx_by_arm[arm]
                    idx_by_arm[arm] += 1
                    qp = pass_by_arm[arm][k]
                    se = err_by_arm.get(arm, 0) if not qp else 0
                    rows.append({
                        "plan_digest": plan_digest,
                        "run_id": asg["run_id"],
                        "status": "completed",
                        "material_sha256": asg["material_sha256"],
                        "scorer_blinded": True,
                        "quality_pass": qp,
                        "active_seconds": sec_by_arm[arm],
                        "serious_evidence_errors": se,
                    })
                p = Path(tmp) / f"obs-{len(rows)}-{sec_by_arm['E_prefill']}-{err_by_arm.get('E_prefill',0)}.jsonl"
                p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
                return pilot_prep.summarize(plan, p)["decision_gate"]

            # 4a. Advance full L2: E (+25pp vs S), S (+25pp vs B), time ratio 1.5x < 2.0x, 0 serious errors
            g_adv = _make_obs(
                {"B_compact": [True, True, False, False], "S_prefill_single": [True, True, True, False],
                 "E_manual": [True, True, True, True], "E_prefill": [True, True, True, True]},
                {"B_compact": 60, "S_prefill_single": 80, "E_manual": 180, "E_prefill": 120},
            )
            self.assertEqual(g_adv["recommendation"], "advance_full_l2_with_prefill")

            # 4b. Converge to single-context copilot: E == S (0pp gain), S > B
            g_single = _make_obs(
                {"B_compact": [True, False, False, False], "S_prefill_single": [True, True, True, False],
                 "E_manual": [True, True, True, False], "E_prefill": [True, True, True, False]},
                {"B_compact": 60, "S_prefill_single": 80, "E_manual": 190, "E_prefill": 130},
            )
            self.assertEqual(g_single["recommendation"], "converge_to_single_context_copilot_and_reserve_l2")

            # 4c. Converge to compact rules: S <= B and E == S
            g_compact = _make_obs(
                {"B_compact": [True, True, True, False], "S_prefill_single": [True, True, True, False],
                 "E_manual": [True, True, True, False], "E_prefill": [True, True, True, False]},
                {"B_compact": 60, "S_prefill_single": 90, "E_manual": 190, "E_prefill": 140},
            )
            self.assertEqual(g_compact["recommendation"], "converge_to_compact_rules_and_stat_cli")

            # 4d. Halt on serious evidence error increase in E_prefill
            g_halt = _make_obs(
                {"B_compact": [True, True, True, False], "S_prefill_single": [True, True, True, False],
                 "E_manual": [True, True, True, False], "E_prefill": [True, True, True, False]},
                {"B_compact": 60, "S_prefill_single": 80, "E_manual": 140, "E_prefill": 100},
                err_by_arm={"E_prefill": 2},
            )
            self.assertEqual(g_halt["recommendation"], "halt_serious_error_increase")

    def test_m1_host_acceptance_and_public_case_studies(self):
        m1 = _load_script("check_host_acceptance_p2", "scripts/check-host-acceptance.py")
        report = m1.run_host_acceptance()
        self.assertEqual(report["local_cli_mcp_acceptance"], "passed", msg=report)
        self.assertEqual(report["interactive_gui_host_acceptance"], "not_run")
        self.assertEqual(report["external_llm_status"], "not_run")

        cs = _load_script("render_case_studies_p2", "scripts/render-case-studies.py")
        summary = cs.evaluate_public_cases(ROOT / "docs" / "evaluation" / "public-disputed-cases-v1.json")
        self.assertEqual(summary["external_llm_status"], "not_run")
        by_code = {c["case_code"]: c for c in summary["cases"]}
        self.assertGreater(by_code["PUB-01"]["ceiling_diff_blockers"], 0)
        self.assertAlmostEqual(by_code["PUB-01"]["design_output"]["attrition"]["differential_attrition"], 6 / 26, places=4)
        self.assertEqual(by_code["PUB-02"]["design_output"]["pseudoreplication_risk"], "high")
        self.assertAlmostEqual(by_code["PUB-02"]["design_output"]["design_effect"], 150.9, places=1)
        self.assertEqual(by_code["PUB-03"]["design_output"]["classification"], "sig_vs_nonsig_illusion")
        self.assertAlmostEqual(by_code["PUB-03"]["design_output"]["interaction_p_value"], 0.288844, places=4)
        self.assertAlmostEqual(by_code["PUB-04"]["design_output"]["e_value_point"], 7.263, places=2)
        self.assertAlmostEqual(by_code["PUB-04"]["design_output"]["e_value_ci"], 3.0, places=2)


if __name__ == "__main__":
    unittest.main()
