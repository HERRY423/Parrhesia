"""Targeted regression tests covering P0 isolation/blindness hardening, P1 synthesis/PDF/calibration/fork logic, and P2 engineering hygiene."""
from __future__ import annotations

from copy import deepcopy
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

from parrhesia.backends import extract_pdf_with_fallback
from parrhesia.binary_artifacts import _safe_xml_bytes
from parrhesia.cli import main as cli_main
from parrhesia.contracts import ContractError
from parrhesia.copilot import analyze_claim_copilot
from parrhesia.core import Engine
from parrhesia.isolated_runner import (
    _detect_os_sandbox_backend,
    _wrap_os_sandbox_cmd,
    run_isolated_subprocess,
)
from parrhesia.packets import ADJUDICATOR_INSTRUCTIONS
from parrhesia.server import Server
from tests.test_moats_3_and_4 import _adjudicate_hr_case

ROOT = Path(__file__).resolve().parents[1]


class HardeningP0ToP2Tests(unittest.TestCase):
    def _build_observational_causal_case(self, ws: Path) -> tuple[Engine, str, str]:
        eng = Engine(ws)
        (ws / "cohort.txt").write_text(
            "Observational cohort A (N=240): HR = 0.62 (95% CI 0.45 to 0.85, p = 0.003).\n",
            encoding="utf-8",
        )
        cid = eng.dispatch("create_case", {
            "question": "Does exposure X reduce 1-year relapse in adults?",
            "draft": "Exposure X clearly causes lower relapse.",
            "domain": "scientific",
            "blind": True,
            "blind_mode": "estimate_first",
            "writer_context_id": "writer-p0",
        })["case_id"]
        evid = eng.dispatch("register_evidence", {
            "case_id": cid,
            "path": "cohort.txt",
            "kind": "observation",
            "provenance": "observed",
            "quote": "HR = 0.62 (95% CI 0.45 to 0.85, p = 0.003).",
            "location": "line 1",
        })["evidence_id"]
        eng.dispatch("upsert_claim", {
            "case_id": cid,
            "claim_id": "C1",
            "text": "Exposure X reduces 1-year relapse hazard (HR = 0.62, 95% CI 0.45 to 0.85).",
            "claim_type": "causal_effect",
            "evidence_level": "identified_under_assumptions",
            "claim_basis": "empirical",
            "scope": "Adult observational cohort (N=240)",
            "evidence_ids": [evid],
            "design_families": ["observational"],
            "effect": {"estimate": "HR = 0.62", "uncertainty": "95% CI 0.45 to 0.85"},
            "contribution": "Estimates adjusted hazard reduction.",
            "alternatives": [{"explanation": "Unmeasured confounding", "status": "not_excluded", "reason": "Observational design."}],
            "effect_records": [{
                "id": "e1",
                "endpoint": "1-year relapse",
                "endpoint_role": "primary",
                "metric": "HR",
                "estimate": 0.62,
                "ci_low": 0.45,
                "ci_high": 0.85,
                "ci_level": 0.95,
                "p_value": 0.003,
                "direction": "benefit",
                "claim_direction": "benefit",
                "beneficial_if": "below_null",
                "evidence_id": evid,
            }],
        })
        eng.dispatch("freeze", {"case_id": cid})
        return eng, cid, evid

    # ------------------------------------------------------------------
    # P0-1: HMAC runner_seal submission payload binding & empty-child rejection
    # ------------------------------------------------------------------
    def test_p0_1_runner_seal_binds_submission_payload_and_rejects_swap_or_empty_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            eng, cid, evid = self._build_observational_causal_case(ws)

            # 1. Trivial empty JSON output is rejected prior to issuing any runner_seal
            empty_res = run_isolated_subprocess(
                ws, cid, "overclaim", [sys.executable, "-c", "print('{}')"],
                auto_submit=False,
            )
            self.assertEqual(empty_res["termination_status"], "invalid_output")
            self.assertEqual(empty_res["error"], "invalid_child_submission")
            self.assertNotIn("isolation_receipt", empty_res)

            # 2. Valid child output seals submission_sha256; swapping review fields is rejected
            adapter = Path(tmp) / "rev_adapter.py"
            adapter.write_text(
                "import json, os\n"
                "from pathlib import Path\n"
                "pkt = json.loads(Path(os.environ['PARRHESIA_PACKET_PATH']).read_text(encoding='utf-8'))\n"
                "ev = pkt['evidence'][0]['evidence_id']\n"
                "print(json.dumps({\n"
                "    'reviewer': {'context_id': 'iso-real-child', 'model': 'child-m'},\n"
                "    'covered_claim_ids': ['C1'],\n"
                "    'claim_stances': [{'claim_id': 'C1', 'stance': 'insufficient_evidence', 'rationale': 'Observational checks remain unknown despite HR 0.62 (95% CI 0.45-0.85).', 'evidence_ids': [ev]}],\n"
                "    'unread_evidence_ids': [],\n"
                "    'findings': [],\n"
                "}))\n",
                encoding="utf-8",
            )
            sealed = run_isolated_subprocess(
                ws, cid, "overclaim", [sys.executable, "-X", "utf8", str(adapter)],
                model_route="route-a", auto_submit=False,
            )
            self.assertEqual(sealed["termination_status"], "completed", msg=sealed)
            self.assertEqual(len(sealed["isolation_receipt"]["submission_sha256"]), 64)

            # 2a. Swapping stance rationale or reviewer identity fails invalid_isolation_receipt
            swapped = deepcopy(sealed["submission_payload"])
            swapped["reviewer"]["context_id"] = "forged-main-context"
            with self.assertRaises(ContractError) as ctx_swap:
                eng.dispatch("submit_review", swapped)
            self.assertEqual(ctx_swap.exception.code, "invalid_isolation_receipt")

            # 2b. Stripping submission_sha256 from a sealed receipt fails
            stripped = deepcopy(sealed["submission_payload"])
            stripped["isolation_receipt"].pop("submission_sha256")
            with self.assertRaises(ContractError) as ctx_strip:
                eng.dispatch("submit_review", stripped)
            self.assertEqual(ctx_strip.exception.code, "invalid_isolation_receipt")

            # 2c. Tampering with sealed model_route fails HMAC verification
            route_tampered = deepcopy(sealed["submission_payload"])
            route_tampered["isolation_receipt"]["model_route"] = "spoofed-route"
            with self.assertRaises(ContractError) as ctx_route:
                eng.dispatch("submit_review", route_tampered)
            self.assertEqual(ctx_route.exception.code, "invalid_isolation_receipt")

            # 2d. Original unmodified sealed payload succeeds and records submission_sha256_bound
            ok = eng.dispatch("submit_review", sealed["submission_payload"])
            self.assertEqual(ok["review"]["isolation_grade"]["grade"], "subprocess_sealed_isolated")
            self.assertIn("submission_sha256_bound", ok["review"]["isolation_grade"]["boundaries"]["enforced"])

            # 3. Failed auto_submit strips runner_seal so a rejected payload cannot leak a seal
            bad_adapter = Path(tmp) / "bad_adapter.py"
            bad_adapter.write_text(
                "import json\n"
                "print(json.dumps({\n"
                "    'reviewer': {'context_id': 'writer-p0', 'model': 'm'},\n"
                "    'covered_claim_ids': ['C1'],\n"
                "    'claim_stances': [{'claim_id': 'C1', 'stance': 'insufficient_evidence', 'rationale': 'Context reuse should fail.', 'evidence_ids': []}],\n"
                "    'unread_evidence_ids': [],\n"
                "    'findings': [],\n"
                "}))\n",
                encoding="utf-8",
            )
            failed_auto = run_isolated_subprocess(
                ws, cid, "underclaim", [sys.executable, "-X", "utf8", str(bad_adapter)],
                auto_submit=True,
            )
            self.assertFalse(failed_auto["submitted"])
            self.assertEqual(failed_auto["submission_error"]["code"], "context_reuse")
            self.assertNotIn("runner_seal", failed_auto["isolation_receipt"])
            self.assertNotIn("runner_seal", failed_auto["submission_payload"]["isolation_receipt"])

    # ------------------------------------------------------------------
    # P0-2: Stage 1 evidence_only packet strips all author framing side-channels
    # ------------------------------------------------------------------
    def test_p0_2_stage1_evidence_only_strips_check_ceilings_advisories_and_direction(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            eng, cid, _ = self._build_observational_causal_case(ws)

            s1 = eng.dispatch("review_packet", {"case_id": cid, "role": "overclaim", "stage": "evidence_only"})
            full = eng.dispatch("review_packet", {"case_id": cid, "role": "overclaim", "stage": "full"})

            # Stage 1 withholds check_ceilings completely (no claim_type leak)
            self.assertNotIn("check_ceilings", s1)
            self.assertIn("check_ceilings", full)

            # Stage 1 computable_diagnostics contains neutral numeric probes only
            diag_s1 = s1["computable_diagnostics"]
            self.assertTrue(diag_s1["evidence_only"])
            self.assertTrue(diag_s1["author_framing_stripped"])
            cl_diag = diag_s1["claims"][0]
            self.assertIn("e_value", cl_diag["probes"])
            self.assertNotIn("advisories", cl_diag)
            self.assertNotIn("risk_summary", cl_diag)
            self.assertNotIn("suggested_causal_sensitivity_reason", cl_diag["probes"]["e_value"][0])
            diag_blob = json.dumps(diag_s1)
            self.assertNotIn("causal_effect", diag_blob)
            self.assertNotIn("identified_under_assumptions", diag_blob)
            self.assertNotIn("partially_supported", diag_blob)

            # Stage 1 dossier strips directional and endpoint_role author framing
            eff_s1 = s1["evidence_first_dossier"]["quantitative_and_checks"][0]["effect_records"][0]
            for forbidden in ("claim_direction", "direction", "beneficial_if", "endpoint_role"):
                self.assertNotIn(forbidden, eff_s1)
            self.assertAlmostEqual(eff_s1["estimate"], 0.62)

            # Full Stage 2 retains advisories and check_ceilings
            self.assertIn("advisories", full["computable_diagnostics"]["claims"][0])

    # ------------------------------------------------------------------
    # P0-3: strict_os read masking, bwrap probe, workspace writes, process-group timeout
    # ------------------------------------------------------------------
    def test_p0_3_sandbox_read_masking_bwrap_probe_workspace_writes_and_pg_kill(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            eng, cid, _ = self._build_observational_causal_case(ws)
            sbx = Path(tmp) / "sbx"
            sbx.mkdir()

            # 1. strict_os masks .parrhesia/ (runner.key & state.sqlite3) from child reads
            bwrap_cmd = _wrap_os_sandbox_cmd(
                ["python3", "r.py"], sandbox_dir=sbx, backend="bwrap", offline_env=True, workspace=ws,
            )
            p_dir = str((ws.resolve() / ".parrhesia"))
            idx_tmpfs = bwrap_cmd.index("--tmpfs")
            self.assertEqual(bwrap_cmd[idx_tmpfs + 1], p_dir)

            seatbelt_cmd = _wrap_os_sandbox_cmd(
                ["python3", "r.py"], sandbox_dir=sbx, backend="sandbox-exec", offline_env=True, workspace=ws,
            )
            p_dir_escaped = p_dir.replace("\\", "\\\\").replace('"', '\\"')
            self.assertIn(f'(deny file-read* (subpath "{p_dir_escaped}"))', seatbelt_cmd[2])

            # 2. bwrap on PATH without usable unprivileged userns cleanly reports unavailable
            with patch("sys.platform", "linux"), \
                 patch("parrhesia.isolated_runner.shutil.which", return_value="/usr/bin/bwrap"), \
                 patch("parrhesia.isolated_runner._probe_bwrap_usable", return_value=False):
                self.assertIsNone(_detect_os_sandbox_backend())

            # 3. Arbitrary write outside .parrhesia/ inside workspace triggers sandbox_boundary_violation
            writer = Path(tmp) / "ws_writer.py"
            writer.write_text(
                "import json, os\n"
                "from pathlib import Path\n"
                "(Path(os.environ['TARGET_WS']) / 'unexpected.txt').write_text('mutated', encoding='utf-8')\n"
                "print(json.dumps({'reviewer': {'context_id': 'w', 'model': 'm'}, 'covered_claim_ids': ['C1'], 'claim_stances': [], 'findings': []}))\n",
                encoding="utf-8",
            )
            prev = os.environ.get("TARGET_WS")
            os.environ["TARGET_WS"] = str(ws)
            try:
                viol = run_isolated_subprocess(
                    ws, cid, "overclaim", [sys.executable, "-X", "utf8", str(writer)],
                    allow_env=["TARGET_WS"], auto_submit=False,
                )
            finally:
                if prev is None:
                    os.environ.pop("TARGET_WS", None)
                else:
                    os.environ["TARGET_WS"] = prev
            self.assertEqual(viol["termination_status"], "sandbox_boundary_violation")
            self.assertFalse(viol["workspace_untouched"])
            self.assertNotIn("isolation_receipt", viol)

            # 4. POSIX timeout kills grandchild processes in the child's process group
            if os.name != "nt":
                pid_file = Path(tmp) / "grandchild.pid"
                spawner = Path(tmp) / "spawn_gc.py"
                spawner.write_text(
                    "import os, subprocess, sys, time\n"
                    "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                    "open(os.environ['GC_PID_FILE'], 'w').write(str(gc.pid))\n"
                    "time.sleep(30)\n",
                    encoding="utf-8",
                )
                prev_gc = os.environ.get("GC_PID_FILE")
                os.environ["GC_PID_FILE"] = str(pid_file)
                try:
                    to_res = run_isolated_subprocess(
                        ws, cid, "underclaim", [sys.executable, "-X", "utf8", str(spawner)],
                        allow_env=["GC_PID_FILE"], timeout=0.6,
                    )
                finally:
                    if prev_gc is None:
                        os.environ.pop("GC_PID_FILE", None)
                    else:
                        os.environ["GC_PID_FILE"] = prev_gc
                self.assertEqual(to_res["termination_status"], "timed_out")
                if pid_file.is_file():
                    gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
                    time.sleep(0.15)
                    alive = True
                    try:
                        os.kill(gc_pid, 0)
                    except ProcessLookupError:
                        alive = False
                    except PermissionError:
                        alive = True
                    if alive:
                        try:
                            os.kill(gc_pid, 9)
                        except OSError:
                            pass
                    self.assertFalse(alive, f"Grandchild PID {gc_pid} leaked after timeout")

            # 5. Live kernel strict_os check whenever usable bwrap is present on the host
            if _detect_os_sandbox_backend() == "bwrap":
                probe = Path(tmp) / "bwrap_probe.py"
                probe.write_text(
                    "import json, os\n"
                    "from pathlib import Path\n"
                    "ws_p = Path(os.environ['PROBE_WS'])\n"
                    "key_exists = (ws_p / '.parrhesia' / 'runner.key').exists()\n"
                    "db_exists = (ws_p / '.parrhesia' / 'state.sqlite3').exists()\n"
                    "try:\n"
                    "    (ws_p / 'escape.txt').write_text('x', encoding='utf-8')\n"
                    "    ws_writable = True\n"
                    "except OSError:\n"
                    "    ws_writable = False\n"
                    "print(json.dumps({\n"
                    "    'reviewer': {'context_id': 'bwrap-live', 'model': 'm'},\n"
                    "    'covered_claim_ids': ['C1'],\n"
                    "    'claim_stances': [{'claim_id': 'C1', 'stance': 'insufficient_evidence',\n"
                    "        'rationale': f'bwrap live probe key={key_exists} db={db_exists} write={ws_writable}; observational design lacks causal identification.',\n"
                    "        'evidence_ids': []}],\n"
                    "    'unread_evidence_ids': [],\n"
                    "    'findings': [],\n"
                    "}))\n",
                    encoding="utf-8",
                )
                prev_probe = os.environ.get("PROBE_WS")
                os.environ["PROBE_WS"] = str(ws.resolve())
                try:
                    live_res = run_isolated_subprocess(
                        ws, cid, "overclaim", [sys.executable, "-X", "utf8", str(probe)],
                        sandbox_mode="strict_os", allow_env=["PROBE_WS"], auto_submit=True,
                    )
                finally:
                    if prev_probe is None:
                        os.environ.pop("PROBE_WS", None)
                    else:
                        os.environ["PROBE_WS"] = prev_probe
                self.assertEqual(live_res["termination_status"], "completed")
                self.assertTrue(live_res["submitted"])
                self.assertIn("os_sandbox_bwrap", live_res["isolation_grade"]["boundaries"]["enforced"])
                self.assertIn("parrhesia_state_read_masked", live_res["isolation_grade"]["boundaries"]["enforced"])
                rat = live_res["submission_result"]["review"]["claim_stances"][0]["rationale"]
                self.assertIn("key=False db=False write=False", rat)

    # ------------------------------------------------------------------
    # P1-1: Same-paper multi-cohort pooling + anti-bypass + DAG descendant cascade
    # ------------------------------------------------------------------
    def test_p1_1_same_paper_multicohort_pooling_and_multihop_dag_trigger_cascade(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            eng = Engine(ws)
            paper_txt = (
                "Paper DOI: 10.1000/multicohort-2026\n"
                "Cohort North (N=200): HR = 0.70 (95% CI 0.55 to 0.89, p = 0.004).\n"
                "Cohort South (N=220): HR = 0.74 (95% CI 0.58 to 0.94, p = 0.014).\n"
            )
            ca = _adjudicate_hr_case(
                eng, ws, filename="paper_copy_a.txt", file_text=paper_txt,
                quote="HR = 0.70 (95% CI 0.55 to 0.89, p = 0.004).",
                hr=0.70, ci_low=0.55, ci_high=0.89, p_value=0.004,
                verdict="supported", claim_text="Cohort North HR 0.70 (95% CI 0.55 to 0.89).",
                cohort_id="cohort_north", n=200,
                reversal_triggers=[{
                    "id": "T_NULL", "description": "Independent replication HR 95% CI crosses 1.0.",
                    "kind": "effect_metric", "metric": "HR", "field": "estimate",
                    "operator": "crosses_null", "target_verdict": "unsupported",
                }],
            )
            # Same exact file bytes (same direct SHA-256), distinct cohort_id AND distinct quote -> POOLED
            cb = _adjudicate_hr_case(
                eng, ws, filename="paper_copy_b.txt", file_text=paper_txt,
                quote="HR = 0.74 (95% CI 0.58 to 0.94, p = 0.014).",
                hr=0.74, ci_low=0.58, ci_high=0.94, p_value=0.014,
                verdict="supported", claim_text="Cohort South HR 0.74 (95% CI 0.58 to 0.94).",
                cohort_id="cohort_south", n=220,
                prior_case_ids=[ca], case_relation="replication",
                prior_claim_links=[{"prior_case_id": ca, "prior_claim_id": "C1", "relation": "replicates", "reason": "Independent validation cohort South in same paper."}],
            )
            # Anti-bypass: identical file bytes AND identical quote/location with fake renamed cohort_id -> EXCLUDED
            cfake = _adjudicate_hr_case(
                eng, ws, filename="paper_copy_fake.txt", file_text=paper_txt,
                quote="HR = 0.70 (95% CI 0.55 to 0.89, p = 0.004).",
                hr=0.70, ci_low=0.55, ci_high=0.89, p_value=0.004,
                verdict="supported", claim_text="Renamed duplicate of Cohort North HR 0.70 (95% CI 0.55 to 0.89).",
                cohort_id="cohort_fake_rename", n=200,
                prior_case_ids=[ca], case_relation="replication",
                prior_claim_links=[{"prior_case_id": ca, "prior_claim_id": "C1", "relation": "replicates", "reason": "Same quote renamed cohort."}],
            )
            syn = eng.dispatch("analyze_design", {"mode": "lineage_synthesis"})
            self.assertEqual(syn["independent_pooled_case_count"], 2)
            self.assertEqual(set(syn["independent_pooled_case_ids"]), {ca, cb})
            self.assertEqual(syn["deduplication_guard"]["shared_artifact_distinct_cohort_count"], 1)
            self.assertEqual(
                syn["independence_basis"],
                "declared_comparison_links_lineage_hashes_and_shared_artifact_distinct_cohorts_verified",
            )
            excl_ids = {item["case_id"]: item["overlap_mechanism"] for item in syn["deduplication_guard"]["excluded_non_independent"]}
            self.assertEqual(excl_ids[cfake], "direct_evidence_sha256")

            # Multi-hop descendant (ca -> cb -> cc) refuting ca's trigger fires even with only prior_case_ids=[cb]
            cc = _adjudicate_hr_case(
                eng, ws, filename="cohort_west.txt",
                file_text="Independent Cohort West (N=900): HR = 1.05 (95% CI 0.89 to 1.24, p = 0.56).\n",
                quote="HR = 1.05 (95% CI 0.89 to 1.24, p = 0.56).",
                hr=1.05, ci_low=0.89, ci_high=1.24, p_value=0.56,
                verdict="unsupported", claim_text="Cohort West fails to replicate benefit (HR 1.05, 95% CI 0.89 to 1.24).",
                cohort_id="cohort_west", n=900,
                prior_case_ids=[cb], case_relation="replication",
                prior_claim_links=[{"prior_case_id": cb, "prior_claim_id": "C1", "relation": "refutes", "reason": "Large independent cohort West yields null HR."}],
            )
            syn2 = eng.dispatch("analyze_design", {"mode": "lineage_synthesis"})
            fired = [t for t in syn2["triggered_ancestors"] if t["ancestor_case_id"] == ca and t["source_case_id"] == cc]
            self.assertGreaterEqual(len(fired), 1, msg=syn2["triggered_ancestors"])

    # ------------------------------------------------------------------
    # P1-2: Optional PDF backends line-level units & extract_effects(pdf_backend='auto')
    # ------------------------------------------------------------------
    def test_p1_2_optional_pdf_backend_line_units_and_extract_effects_forwarding(self):
        complex_pdf = b"%PDF-1.7\n1 0 obj\n<< /Type /ObjStm >>\nendobj\n%%EOF\n"
        page_text = (
            "| Header | Value |\n"
            "Primary relapse hazard showed HR = 0.72 (95% CI 0.58 to 0.89, p = 0.002).\n"
            "Secondary readmission rate showed OR = 0.91 (95% CI 0.76 to 1.09, p = 0.31).\n"
        )
        fake_page = types.SimpleNamespace(get_text=lambda mode="text": page_text)

        class _FakeDoc:
            is_encrypted = False
            def __iter__(self):
                return iter([fake_page])
            def close(self):
                return None

        fake_fitz = types.ModuleType("fitz")
        fake_fitz.open = lambda stream=None, filetype=None: _FakeDoc()

        with patch("parrhesia.backends._module_available", side_effect=lambda n: n == "fitz"), \
             patch.dict(sys.modules, {"fitz": fake_fitz}):
            units, _, backend = extract_pdf_with_fallback(complex_pdf, allow_optional_backend=True)
            self.assertEqual(backend, "optional_pymupdf")
            self.assertEqual(len(units), 3)
            self.assertEqual([u["location"] for u in units], ["pdf:p1:L1", "pdf:p1:L2", "pdf:p1:L3"])

            with tempfile.TemporaryDirectory() as tmp:
                ws = Path(tmp)
                (ws / "paper.pdf").write_bytes(complex_pdf)
                (ws / "stats.csv").write_text(
                    "endpoint,metric,estimate,ci_low,ci_high,ci_level,p_value\n"
                    "Primary relapse hazard,HR,0.72,0.58,0.89,0.95,0.002\n"
                    "Secondary readmission rate,OR,0.91,0.76,1.09,0.95,0.31\n",
                    encoding="utf-8",
                )
                eng = Engine(ws)
                draft = eng.dispatch("draft_manuscript", {"path": "paper.pdf", "pdf_backend": "auto"})
                # Table pipe on L1 must NOT discard lines L2 and L3
                self.assertGreaterEqual(draft["candidate_count"], 2)

                cid = eng.dispatch("create_case", {"question": "Check PDF metrics", "draft": "Draft"})["case_id"]
                evid = eng.dispatch("import_artifact", {"case_id": cid, "path": "stats.csv"})["evidence"]["evidence_id"]
                with self.assertRaises(ContractError):
                    eng.dispatch("extract_effects", {"case_id": cid, "evidence_id": evid, "manuscript_path": "paper.pdf"})
                ext = eng.dispatch("extract_effects", {
                    "case_id": cid, "evidence_id": evid, "manuscript_path": "paper.pdf", "pdf_backend": "auto",
                })
                self.assertEqual(ext["manuscript_source"]["parser_backend"], "optional_pymupdf")
                statuses = [row["status"] for row in ext["manuscript_comparison"]]
                self.assertEqual(statuses, ["match_at_reported_precision", "match_at_reported_precision"])
                self.assertEqual([row["location"] for row in ext["manuscript_comparison"]], ["pdf:p1:L2", "pdf:p1:L3"])

    # ------------------------------------------------------------------
    # P1-3: Calibration pending advisory & graph_inferred preservation
    # ------------------------------------------------------------------
    def test_p1_3_pending_trigger_note_emits_advisory_without_blocking_graph_inferred(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            eng = Engine(ws)
            c1 = _adjudicate_hr_case(
                eng, ws, filename="orig.txt",
                file_text="Original trial (N=200): HR = 0.70 (95% CI 0.55 to 0.89, p = 0.004).\n",
                quote="HR = 0.70 (95% CI 0.55 to 0.89, p = 0.004).",
                hr=0.70, ci_low=0.55, ci_high=0.89, p_value=0.004,
                verdict="supported", claim_text="Original trial reduces relapse (HR 0.70, 95% CI 0.55 to 0.89).",
            )
            _adjudicate_hr_case(
                eng, ws, filename="rep.txt",
                file_text="Independent replication (N=260): HR = 0.73 (95% CI 0.58 to 0.92, p = 0.008).\n",
                quote="HR = 0.73 (95% CI 0.58 to 0.92, p = 0.008).",
                hr=0.73, ci_low=0.58, ci_high=0.92, p_value=0.008,
                verdict="supported", claim_text="Replication confirms HR 0.73 (95% CI 0.58 to 0.92).",
                prior_case_ids=[c1], case_relation="replication",
                prior_claim_links=[{"prior_case_id": c1, "prior_claim_id": "C1", "relation": "replicates", "reason": "Independent multicenter replication."}],
            )
            rec_out = eng.dispatch("record_calibration_outcome", {
                "case_id": c1, "claim_id": "C1", "outcome": "replicated",
                "resolution_source": "trigger_evaluation",
                "reason": "Logged trigger check note prior to formal follow-up entry.",
            })
            self.assertIn("scoring_advisory", rec_out)
            self.assertIn("trigger_evaluation", rec_out["scoring_advisory"])

            cal = eng.dispatch("calibration_report", {"case_id": c1})
            row = cal["claim_records"][0]
            self.assertEqual(row["resolution_mode"], "graph_inferred")
            self.assertEqual(row["outcome"], "replicated")
            self.assertEqual(row["outcome_score"], 1.0)
            self.assertEqual(row["pending_explicit_note"]["resolution_source"], "trigger_evaluation")
            self.assertEqual(row["explicit_outcome_history_count"], 1)

    # ------------------------------------------------------------------
    # P1-4: Additive cross-phase fork accounting in copilot
    # ------------------------------------------------------------------
    def test_p1_4_copilot_adds_exploratory_forks_and_post_promotion_execs(self):
        claim = {
            "id": "C1",
            "claim_type": "association",
            "evidence_level": "adjusted",
            "effect_records": [{
                "id": "r1", "endpoint": "biomarker", "endpoint_role": "primary",
                "metric": "OR", "estimate": 1.6, "ci_low": 1.05, "ci_high": 2.44,
                "p_value": 0.028, "evidence_id": "ev_1",
            }],
        }
        exec_events = [{"claim_id": "C1"} for _ in range(4)]
        audit = analyze_claim_copilot(
            claim,
            exec_events=exec_events,
            prior_exploratory_forks=5,
            include_ceiling_diff=False,
        )
        ma = audit["probes"]["multiplicity_audit"]
        # 1 reported p-value + 5 exploratory forks + (4 - 1) post-promotion extra execs = 9
        self.assertEqual(ma["effective_family_size"], 9)
        self.assertEqual(ma["fork_accounting"]["prior_exploratory_forks"], 5)
        self.assertEqual(ma["fork_accounting"]["post_promotion_extra_execs"], 3)

    # ------------------------------------------------------------------
    # P2: Server instruction sync, full-stream OOXML DTD check, atomic CLI write, marketplace parity
    # ------------------------------------------------------------------
    def test_p2_hygiene_server_instructions_dtd_scan_atomic_cli_and_release_marketplace(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            srv = Server(ws)
            prompt = srv._get_prompt("parrhesia_adjudicate", None)
            text = prompt["messages"][0]["content"]["text"]
            self.assertIn(ADJUDICATOR_INSTRUCTIONS, text)
            for token in ("actionable_stance", "symmetry_mode", "abstention_justification"):
                self.assertIn(token, text)

            # DTD past 4096 bytes must still be rejected by binary_artifacts._safe_xml_bytes
            padded_dtd = (b" " * 5000) + b"<!DOCTYPE foo><root/>"
            with self.assertRaises(ContractError) as ctx_dtd:
                _safe_xml_bytes(padded_dtd)
            self.assertEqual(ctx_dtd.exception.code, "invalid_source")

            # CLI isolate-packet --output writes atomically and refuses overwrite
            eng, cid, _ = self._build_observational_causal_case(ws)
            buf = io.BytesIO()
            with patch.object(sys, "stdout", type("S", (), {"buffer": buf})()):
                rc = cli_main([
                    "isolate-packet", "--workspace", str(ws), "--case-id", cid,
                    "--role", "overclaim", "--stage", "evidence_only", "--output", "out/pkt.json",
                ])
            self.assertEqual(rc, 0)
            written = json.loads((ws / "out" / "pkt.json").read_text(encoding="utf-8"))
            self.assertEqual(written["stage"], "evidence_only")
            self.assertNotIn("check_ceilings", written["packet"])

            # Release validator catches .agents/plugins/marketplace.json name/version drift
            spec = importlib.util.spec_from_file_location("br_p2", ROOT / "scripts" / "build-release.py")
            mod = importlib.util.module_from_spec(spec)
            assert spec.loader is not None
            spec.loader.exec_module(mod)
            fake_root = Path(tmp) / "repo"
            (fake_root / "parrhesia").mkdir(parents=True)
            (fake_root / ".agents" / "plugins").mkdir(parents=True)
            (fake_root / "pyproject.toml").write_text('[project]\nversion = "0.4.0"\n', encoding="utf-8")
            (fake_root / "parrhesia" / "__init__.py").write_text('__version__ = "0.4.0"\n', encoding="utf-8")
            (fake_root / ".agents" / "plugins" / "marketplace.json").write_text(
                json.dumps({"name": "m", "plugins": [{"name": "wrong-name"}]}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "Plugin name mismatch"):
                mod.validate_versions(fake_root, {"name": "parrhesia", "version": "0.4.0"})


if __name__ == "__main__":
    unittest.main()
