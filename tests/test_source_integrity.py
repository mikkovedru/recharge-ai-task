"""Desktop modules must parse even when native GUI tests are skipped."""
import ast
from pathlib import Path


def test_python_sources_parse_without_optional_runtime_dependencies():
    root = Path(__file__).resolve().parents[1]
    for directory in (root / "recharge_ai_task", root / "scripts"):
        for path in sorted(directory.rglob("*.py")):
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
