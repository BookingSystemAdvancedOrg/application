#!/usr/bin/env python3
"""Prints every file under shared/ that one function reaches, one per line.

    scripts/function_deps.py <function> [--root DIR]

Reads the code (ast), never imports it: transitive, relative and in-function
imports, the __init__ files on the way, and string literals such as
'shared.x'. Exits 1 when a file does not parse or a shared import does not
resolve, so scripts/changed-functions.sh can release the function instead of
trusting a short list.
"""

import argparse
import ast
import re
import sys
from pathlib import Path

LITERAL = re.compile(r"shared(\.\w+)+")


class Unresolved(Exception):
    pass


def parse(path):
    return ast.parse(path.read_bytes(), filename=str(path))


def find(root, parts):
    """(files a module import runs, whether it is a package); None if absent."""
    files = []
    for i in range(1, len(parts) + 1):
        base = root.joinpath(*parts[:i])
        init = base / "__init__.py"
        if i == len(parts) and not init.is_file() and base.with_suffix(".py").is_file():
            return [*files, base.with_suffix(".py")], False
        if not base.is_dir():
            return None
        if init.is_file():
            files.append(init)
    return files, True


def bound_names(init):
    """Names an __init__ file defines itself."""
    if not init.is_file():
        return set()
    names = set()
    for node in ast.walk(parse(init)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((a.asname or a.name).split(".")[0] for a in node.names)
    return names


def imported(root, path):
    """The files under shared/ that one source file imports or names."""
    out = set()

    def need(parts):
        found = find(root, parts)
        if not found:
            raise Unresolved(f"{path.relative_to(root)}: {'.'.join(parts)}")
        out.update(found[0])
        return found[1]

    for node in ast.walk(parse(path)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == "shared":
                    need(alias.name.split("."))
        elif isinstance(node, ast.ImportFrom):
            parts = node.module.split(".") if node.module else []
            if node.level:
                package = list(path.relative_to(root).parent.parts)
                if package[:1] != ["shared"]:
                    continue
                parts = package[: len(package) - node.level + 1] + parts
            if parts[:1] != ["shared"] or not need(parts):
                continue
            for alias in node.names:
                submodule = find(root, [*parts, alias.name])
                if submodule:
                    out.update(submodule[0])
                elif alias.name not in bound_names(root.joinpath(*parts, "__init__.py")):
                    raise Unresolved(f"{path.relative_to(root)}: {'.'.join([*parts, alias.name])}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and LITERAL.fullmatch(node.value):
            # Longest part that is a module: 'shared.tenant.requests' is shared/tenant.py.
            parts = node.value.split(".")
            while len(parts) > 1:
                found = find(root, parts)
                if found:
                    out.update(found[0])
                    break
                parts.pop()
    return out


def dependencies(root, function):
    todo = list((root / "functions" / function).rglob("*.py"))
    seen = set()
    while todo:
        for path in imported(root, todo.pop()):
            if path not in seen:
                seen.add(path)
                todo.append(path)
    return sorted(p.relative_to(root).as_posix() for p in seen)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("function")
    parser.add_argument("--root", default=".")
    args = parser.parse_args()
    try:
        for name in dependencies(Path(args.root).resolve(), args.function):
            print(name)
    except (Unresolved, SyntaxError, ValueError, OSError) as exc:
        sys.exit(f"function_deps: {args.function}: {exc}")


if __name__ == "__main__":
    main()
