# CodingDude — a personal coding agent.
# Copyright (C) 2025 Cyberflex (https://www.cyberflex.io)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""Repo map: a compact, budget-sized overview of a codebase — file tree plus
key signatures (functions/classes) — auto-included at session start so the
agent orients in one hop instead of twenty tool calls.

Python signatures come from the ast module; JS/TS from tree-sitter. When the
map exceeds its budget, signature sections drop first (the file tree survives).
"""

import ast
import os
from pathlib import Path
from typing import NamedTuple

from pydantic_ai.toolsets import FunctionToolset

from codingdude.pyparse import parse_python

from .tools import skip_dir

SOURCE_EXTENSIONS = {'.py', '.js', '.jsx', '.mjs', '.ts', '.tsx'}
DEFAULT_BUDGET = 6000


def _python_signatures(path: Path) -> list[str]:
    try:
        tree = parse_python(path.read_text(encoding='utf-8', errors='replace'))
    except (SyntaxError, OSError):
        return []

    def args_str(node) -> str:
        try:
            names = [a.arg for a in node.args.args]
            if node.args.vararg:
                names.append(f'*{node.args.vararg.arg}')
            if node.args.kwarg:
                names.append(f'**{node.args.kwarg.arg}')
            return ', '.join(names)
        except Exception:
            return ''

    sigs = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            sigs.append(f'    def {node.name}({args_str(node)})')
        elif isinstance(node, ast.ClassDef):
            sigs.append(f'    class {node.name}')
    return sigs


def js_signatures(path: Path) -> list[str]:
    """Top-level JS/TS function/class signatures (tree-sitter; [] if unavailable)."""
    try:
        source = path.read_bytes()
    except OSError:
        return []
    return js_signatures_source(source, path.suffix)


def js_signatures_source(source: bytes, suffix: str) -> list[str]:
    """Formatted signatures from raw source bytes (suffix like '.ts')."""
    return [
        f'    {sym.kind} {sym.name}{" = fn" if sym.kind == "const" else ""}'
        for sym in js_symbols_source(source, suffix)
    ]


class Symbol(NamedTuple):
    """One code symbol in the repo map: kind, name, file, and line span."""
    kind: str
    name: str
    line: int


def js_symbols_source(source: bytes, suffix: str) -> list[Symbol]:
    """Structured JS/TS symbols from raw source bytes (suffix like '.ts').

    Single source of truth for both the repo map's formatted signatures and
    structure.py's per-file outlines (#100): kind/name/1-based line.
    """
    try:
        from tree_sitter import Parser

        from .jslang import language_for
    except ImportError:
        return []
    parser = Parser(language_for(suffix))
    try:
        tree = parser.parse(source)
    except Exception:
        return []

    def name_of(node):
        name_node = node.child_by_field_name('name')
        return name_node.text.decode() if name_node else None

    symbols: list[Symbol] = []

    def walk(node, depth):
        if node.type in ('function_declaration', 'class_declaration') and depth <= 2:
            name = name_of(node)
            if name:
                kind = 'class' if 'class' in node.type else 'function'
                symbols.append(Symbol(kind, name, node.start_point[0] + 1))
                return
        if node.type == 'variable_declarator' and depth <= 2:
            value = node.child_by_field_name('value')
            if value is not None and value.type in ('arrow_function', 'function_expression'):
                name_node = node.child_by_field_name('name')
                if name_node:
                    symbols.append(
                        Symbol('const', name_node.text.decode(), node.start_point[0] + 1))
                    return
        for child in node.children:
            walk(child, depth + 1)

    walk(tree.root_node, 0)
    return symbols


def source_files(root: Path, max_files: int) -> list[Path]:
    """The project's source for an overview, at most `max_files` of them.

    Directories are pruned before descending: listing everything first took 14 s
    here, nearly all of it inside `.venv` and `node_modules`. Dot directories are
    no source either: worktrees and skills in them used up the whole allowance
    before the project's own code was reached. Nor is build output.
    """
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if not skip_dir(d) and not d.startswith('.')
            and d not in ('dist', 'build'))
        for name in sorted(filenames):
            if Path(name).suffix in SOURCE_EXTENSIONS:
                files.append(Path(dirpath, name))
                if len(files) >= max_files:
                    return files
    return files


def build_repo_map(workdir: Path, budget: int = DEFAULT_BUDGET,
                   extensions: set[str] | None = None) -> str:
    """Compact map: source file tree + signatures, within budget chars.

    The walk prunes skip-dirs *before descending* (os.walk with an in-place
    dirnames filter), so .venv/node_modules trees are never enumerated — an
    earlier rglob('*') version listed every file under them first and filtered
    per file, costing seconds on repos with big dependency trees.
    """
    exts = extensions or SOURCE_EXTENSIONS
    root = Path(workdir)
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not skip_dir(d))
        for name in sorted(filenames):
            if Path(name).suffix in exts:
                files.append(Path(dirpath, name).relative_to(root))

    lines: list[str] = []
    size = 0

    def add(line: str) -> bool:
        nonlocal size
        if size + len(line) + 1 > budget:
            return False
        lines.append(line)
        size += len(line) + 1
        return True

    add(f'[repo: {len(files)} source files]')
    added_dirs: set[str] = set()
    for rel in files:
        parts = rel.parts
        truncated = False
        for i in range(1, len(parts)):
            d = '/'.join(parts[:i]) + '/'
            if d not in added_dirs:
                added_dirs.add(d)
                if not add('  ' * (i - 1) + parts[i - 1] + '/'):
                    truncated = True
                    break
        if truncated:
            continue
        if not add('  ' * (len(parts) - 1) + parts[-1]):
            continue
        if size >= budget:
            break  # nothing further fits; stop reading/parsing files
        if rel.suffix == '.py':
            for sig in _python_signatures(root / rel):
                if not add(sig):
                    break
        elif rel.suffix in {'.js', '.jsx', '.mjs', '.ts', '.tsx'}:
            for sig in js_signatures(root / rel):
                if not add(sig):
                    break
    return '\n'.join(lines)


def build_repo_map_toolset(workdir: Path) -> FunctionToolset:
    """The `repo_map` tool: on-demand compact overview (also auto-included in
    instructions when configured)."""

    def repo_map() -> str:
        return build_repo_map(workdir) or '(empty workdir)'

    return FunctionToolset([repo_map])
