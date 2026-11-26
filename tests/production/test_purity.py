"""The planning domain is pure: no float, no eval/exec, no forbidden imports."""

import ast
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
DOMAIN_DIR = REPO_ROOT / "app" / "modules" / "production" / "domain"
DOMAIN_FILES = sorted(DOMAIN_DIR.rglob("*.py"))
LINT_IMPORTS = Path(sys.executable).parent / "lint-imports"

FORBIDDEN_IMPORT_ROOTS = {
    "fastapi",
    "starlette",
    "sqlalchemy",
    "psycopg",
    "alembic",
    "pydantic",
}
FORBIDDEN_CALLS = {"eval", "exec", "compile", "__import__", "getattr", "setattr", "globals", "locals"}


def test_domain_files_were_found() -> None:
    assert len(DOMAIN_FILES) >= 8


@pytest.mark.parametrize("path", DOMAIN_FILES, ids=lambda p: p.name)
def test_no_float_anywhere_in_the_domain_package(path: Path) -> None:
    tree = ast.parse(path.read_text())
    offences: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "float":
            offences.append(f"line {node.lineno}: name float")
        elif isinstance(node, ast.Constant) and isinstance(node.value, float):
            offences.append(f"line {node.lineno}: float literal {node.value!r}")
        elif isinstance(node, ast.Attribute) and node.attr in {"is_integer", "fromhex"}:
            offences.append(f"line {node.lineno}: float method {node.attr}")
    assert offences == []


@pytest.mark.parametrize("path", DOMAIN_FILES, ids=lambda p: p.name)
def test_no_dynamic_execution_or_forbidden_imports(path: Path) -> None:
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in FORBIDDEN_CALLS, f"{path.name}:{node.lineno} calls {node.func.id}"
        modules: list[str] = []
        if isinstance(node, ast.Import):
            modules = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules = [node.module]
        for module in modules:
            assert module.split(".")[0] not in FORBIDDEN_IMPORT_ROOTS, f"{path.name} imports {module}"
            assert module != "ast" and not module.startswith("ast."), f"{path.name} imports ast"
            if module.startswith("app."):
                assert module.startswith("app.modules.production.domain"), f"{path.name} imports {module}"


def test_importing_the_domain_does_not_load_web_or_database_libraries() -> None:
    code = (
        "import sys, app.modules.production.domain.planning as p; "
        "banned = ('fastapi', 'sqlalchemy', 'starlette', 'psycopg'); "
        "bad = [m for m in sys.modules if m.split('.')[0] in banned]; "
        "print(bad); sys.exit(1 if bad else 0)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=REPO_ROOT, capture_output=True, text=True, stdin=subprocess.DEVNULL
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_import_linter_contracts_hold_for_the_repository() -> None:
    result = subprocess.run(
        [str(LINT_IMPORTS)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        stdin=subprocess.DEVNULL,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Production domain is pure" in result.stdout
    assert "0 broken" in result.stdout


def test_import_linter_detects_a_violation(tmp_path: Path) -> None:
    """Prove that the contract is not vacuous: a domain module importing sqlalchemy breaks it."""
    pkg = tmp_path / "app" / "modules" / "production" / "domain"
    pkg.mkdir(parents=True)
    for directory in (
        tmp_path / "app",
        tmp_path / "app" / "modules",
        tmp_path / "app" / "modules" / "production",
        pkg,
    ):
        (directory / "__init__.py").write_text("")
    (pkg / "bad.py").write_text("import sqlalchemy\n")
    config = tmp_path / "linter.toml"
    config.write_text(
        textwrap.dedent(
            """
            [tool.importlinter]
            root_package = "app"
            include_external_packages = true

            [[tool.importlinter.contracts]]
            name = "Production domain is pure"
            type = "forbidden"
            source_modules = ["app.modules.production.domain"]
            forbidden_modules = ["sqlalchemy"]
            """
        )
    )
    result = subprocess.run(
        [str(LINT_IMPORTS), "--config", str(config)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
        stdin=subprocess.DEVNULL,
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "BROKEN" in result.stdout
