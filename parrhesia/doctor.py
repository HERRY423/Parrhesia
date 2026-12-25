"""Read-only environment, OS sandbox, workspace, and MCP stdio health check (`parrhesia doctor`)."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import platform
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from typing import Any

from . import __version__
from .isolated_runner import _detect_os_sandbox_backend, _probe_bwrap_usable
from .storage import SCHEMA_VERSION, verify_event_chain


def _check_python() -> dict[str, Any]:
    ver = sys.version_info
    ok = ver >= (3, 11)
    bare_python = shutil.which("python")
    bare_python3 = shutil.which("python3")
    warnings: list[str] = []
    if not bare_python:
        warnings.append(
            "Bare `python` is not on PATH; configure MCP host `python` to this exact interpreter: "
            f"{sys.executable}"
        )
    elif Path(bare_python).resolve() != Path(sys.executable).resolve():
        warnings.append(
            f"Bare `python` ({bare_python}) differs from current interpreter ({sys.executable}); "
            "set explicit interpreter path in host MCP config if needed."
        )
    return {
        "status": "ok" if (ok and not warnings) else ("fail" if not ok else "warn"),
        "version": platform.python_version(),
        "executable": sys.executable,
        "bare_python": bare_python,
        "bare_python3": bare_python3,
        "warnings": warnings,
    }


def _check_os_sandbox() -> dict[str, Any]:
    plat = sys.platform
    backend = _detect_os_sandbox_backend()
    if plat.startswith("linux"):
        bwrap_path = shutil.which("bwrap")
        if bwrap_path and backend == "bwrap":
            return {
                "status": "ok",
                "platform": plat,
                "strict_os_available": True,
                "backend": "bwrap",
                "binary": bwrap_path,
                "note": "Linux bubblewrap with usable unprivileged userns detected.",
            }
        if bwrap_path:
            usable = _probe_bwrap_usable(bwrap_path)
            return {
                "status": "warn",
                "platform": plat,
                "strict_os_available": bool(usable),
                "backend": "bwrap" if usable else None,
                "binary": bwrap_path,
                "note": (
                    "bwrap is installed but unprivileged userns probe failed (AppArmor/kernel restriction). "
                    "Use sandbox_mode='standard' or enable unprivileged userns for strict_os."
                ),
            }
        return {
            "status": "warn",
            "platform": plat,
            "strict_os_available": False,
            "backend": None,
            "binary": None,
            "note": "Install `bubblewrap` (`bwrap`) for kernel-enforced strict_os isolation; standard subprocess isolation still works.",
        }
    if plat == "darwin":
        sb_path = shutil.which("sandbox-exec")
        return {
            "status": "ok" if backend == "sandbox-exec" else "warn",
            "platform": plat,
            "strict_os_available": backend == "sandbox-exec",
            "backend": backend,
            "binary": sb_path,
            "note": (
                "macOS sandbox-exec detected (runtime Seatbelt execution still depends on host SIP/entitlements)."
                if backend == "sandbox-exec"
                else "sandbox-exec not found on PATH; only sandbox_mode='standard' is available."
            ),
        }
    return {
        "status": "warn",
        "platform": plat,
        "strict_os_available": False,
        "backend": None,
        "binary": None,
        "note": "Windows supports sandbox_mode='standard' (scrubbed env, isolated cwd, workspace snapshot); strict_os requires Linux bwrap or macOS sandbox-exec.",
    }


def _check_optional_deps() -> dict[str, Any]:
    def _has(mod: str) -> bool:
        try:
            return importlib.util.find_spec(mod) is not None
        except (ValueError, ModuleNotFoundError):
            return False

    deps = {
        "jsonschema": _has("jsonschema"),
        "pymupdf_fitz": _has("fitz"),
        "pypdf": _has("pypdf"),
        "scipy": _has("scipy"),
    }
    notes: list[str] = []
    if not deps["jsonschema"]:
        notes.append("Optional `jsonschema` absent (only needed for Draft 2020-12 schema conformance tests).")
    if not deps["pymupdf_fitz"] and not deps["pypdf"]:
        notes.append("Optional PDF backends absent (stdlib PDF reader active; install `pymupdf` or `pypdf` for compressed/complex PDFs via pdf_backend='auto').")
    return {
        "status": "ok",
        "core_runtime_zero_deps": True,
        "available": deps,
        "notes": notes,
    }


def _check_workspace(workspace: Path | None) -> dict[str, Any]:
    if workspace is None:
        return {"status": "skipped", "note": "No --workspace passed."}
    ws = workspace.expanduser()
    if not ws.exists():
        return {"status": "fail", "workspace": str(ws), "note": "Workspace directory does not exist."}
    if not ws.is_dir():
        return {"status": "fail", "workspace": str(ws), "note": "Workspace path is not a directory."}
    state_dir = ws / ".parrhesia"
    db_path = state_dir / "state.sqlite3"
    key_path = state_dir / "runner.key"
    if not db_path.exists():
        return {
            "status": "ok",
            "workspace": str(ws.resolve()),
            "initialized": False,
            "note": "Workspace directory exists and is clean (not initialized by doctor).",
        }
    warnings: list[str] = []
    errors: list[str] = []
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    user_version = None
    event_chain: dict[str, Any] | None = None
    case_count = None
    try:
        conn = sqlite3.connect(uri, uri=True)
        try:
            user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if user_version > SCHEMA_VERSION:
                errors.append(f"Unsupported future schema user_version={user_version} > {SCHEMA_VERSION}.")
            elif user_version < SCHEMA_VERSION:
                warnings.append(f"Legacy schema user_version={user_version}; will migrate on next write.")
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "cases" in tables:
                case_count = int(conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0])
            if "events" in tables:
                event_chain = verify_event_chain(conn)
                if event_chain.get("status") == "tampered":
                    errors.append(f"Event hash chain tampered: broken={event_chain.get('broken_sequences')}")
        finally:
            conn.close()
    except sqlite3.Error as exc:
        errors.append(f"SQLite read-only inspection failed: {exc}")

    key_info: dict[str, Any] = {"exists": key_path.is_file()}
    if key_path.is_file() and os.name != "nt":
        mode = stat.S_IMODE(key_path.stat().st_mode)
        key_info["mode"] = oct(mode)
        if mode & 0o077:
            warnings.append(f"runner.key permissions {oct(mode)} are broader than 0o600; consider `chmod 600`.")
    status = "fail" if errors else ("warn" if warnings else "ok")
    return {
        "status": status,
        "workspace": str(ws.resolve()),
        "initialized": True,
        "read_only_checked": True,
        "schema_user_version": user_version,
        "case_count": case_count,
        "event_chain_status": (event_chain or {}).get("status", "not_present"),
        "runner_key": key_info,
        "warnings": warnings,
        "errors": errors,
    }


def _check_mcp_stdio() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="parrhesia-doctor-mcp-") as tmp:
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "clientInfo": {"name": "parrhesia-doctor", "version": __version__},
                "capabilities": {},
            },
        }
        inited = {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
        list_req = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        payload = "\n".join(json.dumps(m) for m in (init_req, inited, list_req)) + "\n"
        try:
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", "-m", "parrhesia", "serve", "--workspace", tmp],
                input=payload,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return {"status": "fail", "error": f"Failed to launch MCP stdio server: {exc}"}
        if proc.returncode != 0:
            return {"status": "fail", "error": f"MCP server exited {proc.returncode}: {proc.stderr[:300]}"}
        msgs = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        if len(msgs) < 2 or "result" not in msgs[1]:
            return {"status": "fail", "error": "Incomplete JSON-RPC response from MCP server"}
        tools = msgs[1]["result"].get("tools") or []
        wire_bytes = len(json.dumps(tools, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        return {
            "status": "ok" if wire_bytes <= 82_000 else "warn",
            "server_version": (msgs[0].get("result") or {}).get("serverInfo", {}).get("version"),
            "tool_count": len(tools),
            "full_profile_wire_bytes": wire_bytes,
            "wire_budget_bytes": 82_000,
        }


def run_doctor(workspace: str | Path | None = None, *, check_mcp: bool = True) -> dict[str, Any]:
    """Run non-destructive environment, sandbox, workspace, and MCP health diagnostics."""
    checks: dict[str, Any] = {
        "python": _check_python(),
        "os_sandbox": _check_os_sandbox(),
        "optional_dependencies": _check_optional_deps(),
        "workspace": _check_workspace(Path(workspace) if workspace is not None else None),
        "mcp_stdio": _check_mcp_stdio() if check_mcp else {"status": "skipped"},
    }
    statuses = [c.get("status", "ok") for c in checks.values() if isinstance(c, dict)]
    if "fail" in statuses:
        overall = "fail"
    elif "warn" in statuses:
        overall = "warn"
    else:
        overall = "ok"
    return {
        "parrhesia_version": __version__,
        "status": overall,
        "read_only": True,
        "checks": checks,
    }


def format_doctor_text(report: dict[str, Any]) -> str:
    """Format doctor diagnostics into a concise human-readable summary."""
    lines = [
        f"Parrhesia doctor v{report['parrhesia_version']} — overall: {report['status'].upper()} (read-only)",
    ]
    for name, block in report["checks"].items():
        st = block.get("status", "unknown").upper()
        detail = ""
        if name == "python":
            detail = f"Python {block.get('version')} ({block.get('executable')})"
        elif name == "os_sandbox":
            detail = f"platform={block.get('platform')}, strict_os={block.get('strict_os_available')}, backend={block.get('backend')}"
        elif name == "optional_dependencies":
            avail = block.get("available") or {}
            present = [k for k, v in avail.items() if v]
            detail = f"core=stdlib-only, optional_present={present or 'none'}"
        elif name == "workspace":
            if st == "SKIPPED":
                detail = block.get("note", "")
            elif block.get("initialized"):
                detail = (
                    f"{block.get('workspace')} (schema=v{block.get('schema_user_version')}, "
                    f"cases={block.get('case_count')}, chain={block.get('event_chain_status')})"
                )
            else:
                detail = f"{block.get('workspace', '')} ({block.get('note', '')})"
        elif name == "mcp_stdio":
            if st == "SKIPPED":
                detail = "skipped"
            elif "error" in block:
                detail = block["error"]
            else:
                detail = f"{block.get('tool_count')} tools, full_wire={block.get('full_profile_wire_bytes')}/{block.get('wire_budget_bytes')} B"
        lines.append(f"  [{st}] {name}: {detail}")
        for note in block.get("errors") or ():
            lines.append(f"        ERROR: {note}")
        for note in block.get("warnings") or ():
            lines.append(f"        WARN:  {note}")
        if block.get("note") and name in ("os_sandbox",):
            lines.append(f"        NOTE:  {block['note']}")
        for note in block.get("notes") or ():
            lines.append(f"        NOTE:  {note}")
    return "\n".join(lines) + "\n"
