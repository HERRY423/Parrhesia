"""Build an allowlisted Agent Plugins directory ZIP, without runtime data."""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
from pathlib import Path
import sys
import tomllib
import zipfile


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from parrhesia.policy import check_generated

ROOT_FILES = ("plugin.json", "mcp.json", "README.md", "README.en.md", "AGENTS.md", "pyproject.toml", ".gitignore", "LICENSE", "CHANGELOG.md")
DIRECTORIES = ("parrhesia", "scripts", "skills", "templates", "docs", "tests", "policy", ".agents", ".codex-plugin", ".claude-plugin", ".antigravity-plugin")
EXTENSIONS = {".py", ".md", ".json", ".yaml", ".yml", ".ps1", ".txt"}


def validate_versions(root: Path, manifest: dict) -> None:
    """Read metadata without importing or executing release source code."""
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    tree = ast.parse((root / "parrhesia" / "__init__.py").read_text(encoding="utf-8"))
    versions = [ast.literal_eval(node.value) for node in tree.body
                if isinstance(node, ast.Assign)
                and any(isinstance(target, ast.Name) and target.id == "__version__" for target in node.targets)]
    version = manifest.get("version")
    if not isinstance(version, str) or not version or versions != [version] or project["project"]["version"] != version:
        raise ValueError("Release version mismatch: plugin.json, pyproject.toml and parrhesia/__init__.py must agree")
    for rel in (".codex-plugin/plugin.json", ".claude-plugin/plugin.json", ".claude-plugin/marketplace.json", ".antigravity-plugin/plugin.json"):
        compat_path = root / rel
        if compat_path.is_file():
            compat = json.loads(compat_path.read_text(encoding="utf-8"))
            target_version = compat.get("plugins", [{}])[0].get("version") if rel.endswith("marketplace.json") else compat.get("version")
            if target_version != version:
                raise ValueError(f"Release version mismatch in {rel}")
    agents_market_path = root / ".agents/plugins/marketplace.json"
    if agents_market_path.is_file():
        agents_market = json.loads(agents_market_path.read_text(encoding="utf-8"))
        plugins = agents_market.get("plugins")
        if not isinstance(plugins, list) or not plugins or not isinstance(plugins[0], dict):
            raise ValueError("Malformed plugin entry in .agents/plugins/marketplace.json")
        entry = plugins[0]
        if entry.get("name") != manifest.get("name"):
            raise ValueError("Plugin name mismatch in .agents/plugins/marketplace.json")
        if "version" in entry and entry["version"] != version:
            raise ValueError("Release version mismatch in .agents/plugins/marketplace.json")


def build(output: Path) -> dict:
    check_generated(ROOT)
    manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
    validate_versions(ROOT, manifest)
    files = [ROOT / name for name in ROOT_FILES]
    for directory in DIRECTORIES:
        files.extend(path for path in (ROOT / directory).rglob("*") if path.is_file() and path.suffix in EXTENSIONS and "__pycache__" not in path.parts)
    contents = {}
    for path in sorted(files):
        if not path.is_file() or path.is_symlink() or path.resolve().is_relative_to(ROOT) is False:
            raise ValueError(f"Missing or unsafe release source: {path.name}")
        contents[path.relative_to(ROOT).as_posix()] = path.read_bytes()
    records = {name: {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)} for name, data in contents.items()}
    contents["RELEASE-MANIFEST.json"] = (json.dumps({"name": manifest["name"], "version": manifest["version"], "format": "Agent Plugins 1.0.0", "files": records, "evidence_scope": "package content identity only"}, indent=2) + "\n").encode("utf-8")
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    import io
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in sorted(contents.items()):
            entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o644 << 16
            archive.writestr(entry, data)
    data = buffer.getvalue()
    if output.exists():
        if output.read_bytes() != data:
            raise ValueError("Output already exists with different bytes; choose a new release path")
    else:
        with output.open("xb") as stream:
            stream.write(data)
    return {"path": str(output), "sha256": hashlib.sha256(data).hexdigest(), "files": len(contents), "bytes": len(data)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(build(args.output), ensure_ascii=False, indent=2))
