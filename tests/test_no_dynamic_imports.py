"""scripts/function_deps.py reads imports from the source, so an import made
at run time would hide a shared file from it and a release would be skipped."""

import ast
from pathlib import Path

ROOT = Path(__file__).parents[1]


def dynamic_imports(source):
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        elif isinstance(node, ast.Name):
            names = [node.id]
        elif isinstance(node, ast.Attribute):
            names = [node.attr]
        else:
            continue
        if any(n.split(".")[0] in ("importlib", "__import__") for n in names):
            yield node.lineno


def test_finds_both_forms():
    assert list(dynamic_imports("import importlib\n__import__('shared.x')")) == [1, 2]
    assert list(dynamic_imports("import builtins\nbuiltins.__import__('shared.x')")) == [2]
    assert list(dynamic_imports("from importlib import import_module")) == [1]


def test_shared_and_functions_import_statically():
    found = [
        f"{path.relative_to(ROOT)}:{line}"
        for folder in ("shared", "functions")
        for path in sorted((ROOT / folder).rglob("*.py"))
        for line in dynamic_imports(path.read_text())
    ]
    assert found == []
