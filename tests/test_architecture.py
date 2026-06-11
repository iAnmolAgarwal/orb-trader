"""Broker-swap guarantee: no module outside brokers/ may import kiteconnect.

Swapping Zerodha for another broker must mean adding one adapter file in
brokers/ and changing one config value — this test makes that promise
structural rather than aspirational. AST-based so comments/strings can't
false-positive."""

import ast
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXCLUDED_DIRS = {"venv", ".venv", ".git", "__pycache__", ".pytest_cache",
                 "state", "logs", "data"}


def _python_files_outside_brokers():
    for path in PROJECT_ROOT.rglob("*.py"):
        rel = path.relative_to(PROJECT_ROOT)
        parts = set(rel.parts)
        if parts & EXCLUDED_DIRS:
            continue
        if rel.parts[0] == "brokers":
            continue
        yield path


def _imports_of(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
    return mods


def test_kiteconnect_imported_only_inside_brokers():
    offenders = []
    checked = 0
    for path in _python_files_outside_brokers():
        checked += 1
        for mod in _imports_of(path):
            if mod == "kiteconnect" or mod.startswith("kiteconnect."):
                offenders.append(f"{path.relative_to(PROJECT_ROOT)} imports {mod}")
    assert checked > 10, "sanity: the scan must actually cover the codebase"
    assert offenders == [], (
        "kiteconnect leaked outside brokers/ — broker-swap guarantee broken:\n"
        + "\n".join(offenders))


def test_zerodha_adapter_exists_and_is_the_importer():
    z = PROJECT_ROOT / "brokers" / "zerodha.py"
    assert z.exists()
    assert any(m == "kiteconnect" or m.startswith("kiteconnect.")
               for m in _imports_of(z))
