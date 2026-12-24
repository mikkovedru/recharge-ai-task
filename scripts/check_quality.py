#!/usr/bin/env python3
"""Run built-in deterministic static checks and optional external quality tools."""
from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

CORE_DIRS = (
    "recharge_ai_task/domain",
    "recharge_ai_task/storage",
    "recharge_ai_task/scheduler",
)
CORE_FILES = (
    "recharge_ai_task/provider_registry.py",
    "recharge_ai_task/power.py",
)
PERMISSION_FLAG_ALLOWLIST = frozenset({
    "recharge_ai_task/provider_registry.py",
    "recharge_ai_task/session_delivery.py",
})
FORBIDDEN_PERMISSION_FLAGS = (
    "--dangerously-skip-permissions",
    "--allow-dangerously-skip-permissions",
    "--yolo",
    "--dangerously-bypass-approvals-and-sandbox",
    "bypassPermissions",
)
SAFE_YAML_LOADERS = frozenset({"SafeLoader", "CSafeLoader"})
EXTERNAL_TOOLS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ruff", ("ruff", "check", "recharge_ai_task", "tests")),
    ("pyright", ("pyright",)),
    ("mypy", ("mypy", "recharge_ai_task")),
    ("bandit", ("bandit", "-c", "pyproject.toml", "-r", "recharge_ai_task")),
    ("radon", ("radon", "cc", "-n", "D", "recharge_ai_task")),
    ("pip-audit", ("pip-audit",)),
)


def _iter_python_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    files: list[Path] = []
    for path in sorted(directory.rglob("*.py")):
        if any(part in {"__pycache__", ".venv", "build", "dist"} for part in path.parts):
            continue
        files.append(path)
    return files


def _relpath(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _line_ignored(lines: list[str], lineno: int) -> bool:
    if 1 <= lineno <= len(lines):
        return "quality: ignore" in lines[lineno - 1]
    return False


def _docstring_nodes(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", ())
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                if isinstance(body[0].value.value, str):
                    ids.add(id(body[0].value))
    return ids


def _finding(check: str, path: str, line: int, code: str, message: str) -> dict[str, Any]:
    return {
        "check": check,
        "path": path,
        "line": line,
        "code": code,
        "message": message,
    }


def _collect_import_aliases(tree: ast.AST) -> tuple[set[str], set[str], set[str], set[str], set[str]]:
    pickle_modules: set[str] = set()
    pickle_funcs: set[str] = set()
    yaml_modules: set[str] = set()
    yaml_load_funcs: set[str] = set()
    builtin_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                if alias.name in {"pickle", "_pickle"}:
                    pickle_modules.add(bound)
                elif alias.name == "yaml":
                    yaml_modules.add(bound)
                elif alias.name == "builtins":
                    builtin_modules.add(bound)
        elif isinstance(node, ast.ImportFrom):
            if node.module in {"pickle", "_pickle"}:
                for alias in node.names:
                    if alias.name in {"load", "loads"}:
                        pickle_funcs.add(alias.asname or alias.name)
            elif node.module == "yaml":
                for alias in node.names:
                    if alias.name == "load":
                        yaml_load_funcs.add(alias.asname or alias.name)
    return pickle_modules, pickle_funcs, yaml_modules, yaml_load_funcs, builtin_modules


def _is_safe_yaml_loader(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Name):
        return expr.id in SAFE_YAML_LOADERS
    if isinstance(expr, ast.Attribute):
        return expr.attr in SAFE_YAML_LOADERS
    return False


def _audit_security_file(path: Path, root: Path, tree: ast.AST, lines: list[str]) -> list[dict[str, Any]]:
    rel = _relpath(path, root)
    findings: list[dict[str, Any]] = []
    docstrings = _docstring_nodes(tree)
    pickle_modules, pickle_funcs, yaml_modules, yaml_load_funcs, builtin_modules = _collect_import_aliases(tree)

    check_perm_flags = rel not in PERMISSION_FLAG_ALLOWLIST

    for node in ast.walk(tree):
        lineno = getattr(node, "lineno", 0)
        if _line_ignored(lines, lineno):
            continue

        if isinstance(node, ast.ExceptHandler) and node.type is None:
            findings.append(_finding("security", rel, lineno, "BARE_EXCEPT", "Avoid bare 'except:'; catch specific exceptions."))

        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    findings.append(_finding("security", rel, lineno, "SHELL_TRUE", "Avoid shell=True; pass an explicit argv list."))

            func = node.func
            if isinstance(func, ast.Name):
                if func.id in {"eval", "exec"}:
                    findings.append(_finding("security", rel, lineno, "DYNAMIC_EXEC", f"Avoid '{func.id}()' in production code."))
                elif func.id in pickle_funcs:
                    findings.append(_finding("security", rel, lineno, "PICKLE_LOAD", f"Avoid unsafe pickle deserialization '{func.id}()'."))
                elif func.id in yaml_load_funcs:
                    loader_kw = next((kw for kw in node.keywords if kw.arg == "Loader"), None)
                    loader_arg = loader_kw.value if loader_kw is not None else (node.args[1] if len(node.args) >= 2 else None)
                    if loader_arg is None or not _is_safe_yaml_loader(loader_arg):
                        findings.append(_finding("security", rel, lineno, "UNSAFE_YAML_LOAD", "Use yaml.safe_load() or an explicit SafeLoader."))
            elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                if func.value.id in builtin_modules and func.attr in {"eval", "exec"}:
                    findings.append(_finding("security", rel, lineno, "DYNAMIC_EXEC", f"Avoid 'builtins.{func.attr}()' in production code."))
                elif func.value.id in pickle_modules and func.attr in {"load", "loads"}:
                    findings.append(_finding("security", rel, lineno, "PICKLE_LOAD", f"Avoid unsafe '{func.value.id}.{func.attr}()'."))
                elif func.value.id in yaml_modules and func.attr == "load":
                    loader_kw = next((kw for kw in node.keywords if kw.arg == "Loader"), None)
                    loader_arg = loader_kw.value if loader_kw is not None else (node.args[1] if len(node.args) >= 2 else None)
                    if loader_arg is None or not _is_safe_yaml_loader(loader_arg):
                        findings.append(_finding("security", rel, lineno, "UNSAFE_YAML_LOAD", "Use yaml.safe_load() or an explicit SafeLoader."))

        if check_perm_flags and isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) in docstrings:
                continue
            value = node.value
            for flag in FORBIDDEN_PERMISSION_FLAGS:
                matched = value == flag if flag == "bypassPermissions" else (value == flag or value.startswith(flag + "="))
                if matched:
                    findings.append(
                        _finding(
                            "security",
                            rel,
                            lineno,
                            "FORBIDDEN_PERMISSION_FLAG",
                            f"Permission-bypass flag {flag!r} must not appear outside allowlisted modules.",
                        )
                    )
                    break

    return findings


def _has_future_annotations(tree: ast.Module) -> bool:
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "__future__" and node.level == 0:
            if any(alias.name == "annotations" for alias in node.names):
                return True
    return False


def _missing_param_annotations(fn: ast.FunctionDef | ast.AsyncFunctionDef, *, is_method: bool) -> list[str]:
    missing: list[str] = []
    positional = list(fn.args.posonlyargs) + list(fn.args.args)
    for index, arg in enumerate(positional):
        if is_method and index == 0 and arg.arg in {"self", "cls"}:
            continue
        if arg.annotation is None:
            missing.append(arg.arg)
    if fn.args.vararg is not None and fn.args.vararg.annotation is None:
        missing.append("*" + fn.args.vararg.arg)
    for arg in fn.args.kwonlyargs:
        if arg.annotation is None:
            missing.append(arg.arg)
    if fn.args.kwarg is not None and fn.args.kwarg.annotation is None:
        missing.append("**" + fn.args.kwarg.arg)
    return missing


def _audit_core_file(path: Path, root: Path, tree: ast.Module) -> list[dict[str, Any]]:
    rel = _relpath(path, root)
    findings: list[dict[str, Any]] = []
    if not _has_future_annotations(tree):
        findings.append(_finding("core_typing", rel, 1, "MISSING_FUTURE_ANNOTATIONS", "Missing 'from __future__ import annotations'."))

    def check_func(fn: ast.FunctionDef | ast.AsyncFunctionDef, *, is_method: bool, label: str) -> None:
        missing_params = _missing_param_annotations(fn, is_method=is_method)
        if missing_params:
            findings.append(
                _finding(
                    "core_typing",
                    rel,
                    fn.lineno,
                    "MISSING_PARAM_ANNOTATION",
                    f"Callable '{label}' lacks parameter annotations: {', '.join(missing_params)}.",
                )
            )
        if fn.returns is None:
            findings.append(
                _finding(
                    "core_typing",
                    rel,
                    fn.lineno,
                    "MISSING_RETURN_ANNOTATION",
                    f"Callable '{label}' lacks a return type annotation.",
                )
            )

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            check_func(node, is_method=False, label=node.name)
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    check_func(item, is_method=True, label=f"{node.name}.{item.name}")
    return findings


def _core_target_files(root: Path) -> list[Path]:
    targets: list[Path] = []
    for rel_dir in CORE_DIRS:
        directory = root / rel_dir
        if directory.is_dir():
            for path in sorted(directory.glob("*.py")):
                if path.name != "__init__.py":
                    targets.append(path)
    for rel_file in CORE_FILES:
        path = root / rel_file
        if path.is_file():
            targets.append(path)
    return targets


def run_builtin_checks(root: Path) -> tuple[list[dict[str, Any]], dict[str, int]]:
    findings: list[dict[str, Any]] = []
    prod_files = _iter_python_files(root / "recharge_ai_task")
    test_files = _iter_python_files(root / "tests")
    core_files = set(_core_target_files(root))

    parsed_prod: dict[Path, tuple[ast.Module, list[str]]] = {}
    for path in prod_files + test_files:
        rel = _relpath(path, root)
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=rel)
            compile(tree, rel, "exec")
        except (OSError, SyntaxError, ValueError) as exc:
            lineno = getattr(exc, "lineno", 0) or 0
            findings.append(_finding("syntax", rel, lineno, "SYNTAX_ERROR", str(exc)))
            continue
        if path in prod_files:
            parsed_prod[path] = (tree, source.splitlines())

    for path, (tree, lines) in parsed_prod.items():
        findings.extend(_audit_security_file(path, root, tree, lines))
        if path in core_files:
            findings.extend(_audit_core_file(path, root, tree))

    stats = {
        "production_files": len(prod_files),
        "test_files": len(test_files),
        "core_typed_files": len(core_files),
        "findings": len(findings),
    }
    return findings, stats


def run_external_tools(root: Path, *, require_external: bool = False) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for name, command in EXTERNAL_TOOLS:
        executable = shutil.which(command[0])
        if executable is None:
            results.append({
                "tool": name,
                "status": "missing" if require_external else "skipped",
                "returncode": 1 if require_external else 0,
                "detail": "not installed",
            })
            continue
        proc = subprocess.run(
            [executable, *command[1:]],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        output = (proc.stdout + "\n" + proc.stderr).strip()
        results.append({
            "tool": name,
            "status": "passed" if proc.returncode == 0 else "failed",
            "returncode": proc.returncode,
            "detail": output[:2000],
        })
    return results


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run static quality and security checks.")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1], help="Repository root path.")
    parser.add_argument("--json", action="store_true", help="Emit JSON report.")
    parser.add_argument("--no-external", action="store_true", help="Run only built-in deterministic AST checks.")
    parser.add_argument("--require-external", action="store_true", help="Fail if any external tool is not installed.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    root = args.root.resolve()
    findings, stats = run_builtin_checks(root)
    external_results = [] if args.no_external else run_external_tools(root, require_external=args.require_external)

    builtin_failed = bool(findings)
    external_failed = any(item["status"] in {"failed", "missing"} for item in external_results)
    ok = not (builtin_failed or external_failed)

    report = {
        "ok": ok,
        "root": str(root),
        "stats": stats,
        "findings": findings,
        "external": external_results,
    }

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(
            f"Built-in checks: {stats['production_files']} production files, "
            f"{stats['test_files']} test files, {stats['core_typed_files']} core typed files, "
            f"{stats['findings']} finding(s)."
        )
        for item in findings:
            print(f"  [{item['check']}:{item['code']}] {item['path']}:{item['line']}: {item['message']}")
        for item in external_results:
            label = item["status"].upper()
            suffix = f" ({item['detail']})" if item["detail"] and item["status"] != "passed" else ""
            print(f"  [external:{item['tool']}] {label}{suffix}")

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
