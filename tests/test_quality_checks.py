"""Tests for static quality configuration and deterministic AST quality checks."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_quality.py"


def _load_quality_module():
    spec = importlib.util.spec_from_file_location("check_quality", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_toml(path: Path) -> dict:
    try:
        import tomllib
    except ModuleNotFoundError:
        try:
            import tomli as tomllib  # type: ignore[no-redef]
        except ModuleNotFoundError:
            pytest.skip("tomllib/tomli is not available on this Python version")
    return tomllib.loads(path.read_text(encoding="utf-8"))


def test_pyproject_declares_quality_extra_and_tool_configs():
    data = _load_toml(ROOT / "pyproject.toml")
    quality_extra = data["project"]["optional-dependencies"]["quality"]
    joined = " ".join(quality_extra)
    for package in ("ruff", "pyright", "mypy", "coverage", "hypothesis", "bandit", "pip-audit", "radon", "pytest-xdist"):
        assert package in joined, f"Missing {package} in [project.optional-dependencies].quality"

    tools = data["tool"]
    for section in ("ruff", "mypy", "pyright", "coverage", "bandit"):
        assert section in tools, f"Missing [tool.{section}] in pyproject.toml"
    assert "lint" in tools["ruff"]
    assert "overrides" in tools["mypy"]
    assert "strict" in tools["pyright"]
    assert tools["coverage"]["run"]["branch"] is True
    assert "tests" in tools["bandit"]["exclude_dirs"]


def test_check_quality_passes_on_live_repository():
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--json"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    report = json.loads(proc.stdout)
    assert report["ok"] is True
    assert report["findings"] == []
    assert report["stats"]["production_files"] > 0
    assert report["stats"]["core_typed_files"] > 0
    external_tools = {item["tool"] for item in report["external"]}
    assert external_tools == {"ruff", "pyright", "mypy", "bandit", "radon", "pip-audit"}


def test_builtin_security_checker_catches_dangerous_patterns(tmp_path: Path):
    module = _load_quality_module()
    pkg = tmp_path / "recharge_ai_task"
    pkg.mkdir()
    bad = pkg / "bad.py"
    bad.write_text(
        "import pickle\n"
        "import subprocess\n"
        "import yaml\n"
        "subprocess.run('echo hi', shell=True)\n"
        "eval('1+1')\n"
        "exec('x = 1')\n"
        "pickle.loads(b'data')\n"
        "yaml.load('a: 1')\n"
        "FLAG = '--yolo'\n"
        "try:\n"
        "    pass\n"
        "except:\n"
        "    pass\n",
        encoding="utf-8",
    )

    findings, stats = module.run_builtin_checks(tmp_path)
    codes = {item["code"] for item in findings}
    assert stats["production_files"] == 1
    assert {"SHELL_TRUE", "DYNAMIC_EXEC", "PICKLE_LOAD", "UNSAFE_YAML_LOAD", "FORBIDDEN_PERMISSION_FLAG", "BARE_EXCEPT"} <= codes
    assert sum(1 for item in findings if item["code"] == "DYNAMIC_EXEC") == 2


def test_builtin_core_typing_checker_catches_missing_annotations(tmp_path: Path):
    module = _load_quality_module()
    domain = tmp_path / "recharge_ai_task" / "domain"
    domain.mkdir(parents=True)
    target = domain / "sample.py"
    target.write_text(
        "def helper(x):\n"
        "    return x\n",
        encoding="utf-8",
    )

    findings, stats = module.run_builtin_checks(tmp_path)
    codes = {item["code"] for item in findings}
    assert stats["core_typed_files"] == 1
    assert {"MISSING_FUTURE_ANNOTATIONS", "MISSING_PARAM_ANNOTATION", "MISSING_RETURN_ANNOTATION"} <= codes
