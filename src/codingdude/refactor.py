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
"""Rename/refactor: rename a symbol (function/class) across all project files.

Python uses the ast module (precise, no formatting damage). JS/TS uses
tree-sitter define/reference analysis — same infrastructure as dead-code
detection. Files are rewritten with targeted name replacements only.
"""

import ast
import re
from collections.abc import Callable
from pathlib import Path

from pydantic_ai import ModelRetry
from pydantic_ai.toolsets import FunctionToolset

from codingdude.langs import PINNED_FULL_SUFFIXES
from codingdude.pyparse import parse_python

from .tools import skip_parts

SOURCE_EXTENSIONS = {'.py', '.js', '.jsx', '.mjs', '.ts', '.tsx'}
JS_EXTENSIONS = {'.js', '.jsx', '.mjs', '.ts', '.tsx'}


def _iter_source(workdir: Path):
    root = Path(workdir)
    for f in sorted(root.rglob('*')):
        if not f.is_file() or f.suffix not in SOURCE_EXTENSIONS:
            continue
        if skip_parts(f.relative_to(root)):
            continue
        yield f


def _other_full_files(workdir: Path):
    """Files of full-support languages other than Python/JS/TS."""
    root = Path(workdir)
    others = set(PINNED_FULL_SUFFIXES) - SOURCE_EXTENSIONS
    for f in sorted(root.rglob('*')):
        if not f.is_file() or f.suffix not in others:
            continue
        if skip_parts(f.relative_to(root)):
            continue
        yield f


def _python_replace(path: Path, old: str, new: str) -> int:
    """Replace only identifier-classified occurrences via AST positions."""
    source = path.read_text(encoding='utf-8', errors='replace')
    try:
        tree = parse_python(source)
    except SyntaxError:
        return 0
    by_line: dict[int, list[int]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == old:
            by_line.setdefault(node.lineno - 1, []).append(node.col_offset)
        elif isinstance(node, ast.Attribute) and node.attr == old and node.end_col_offset is not None:
            by_line.setdefault(node.lineno - 1, []).append(node.end_col_offset - len(old))
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == old and alias.asname is None:
                    by_line.setdefault(node.lineno - 1, []).append(alias.col_offset)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == old:
            prefix = 'async def ' if isinstance(node, ast.AsyncFunctionDef) else ('def ' if isinstance(node, ast.FunctionDef) else 'class ')
            by_line.setdefault(node.lineno - 1, []).append(node.col_offset + len(prefix))
    count = 0
    lines = source.split('\n')
    for lineno in sorted(by_line, reverse=True):
        for col in sorted(set(by_line[lineno]), reverse=True):
            line = lines[lineno]
            if line[col:col + len(old)] == old:
                lines[lineno] = line[:col] + new + line[col + len(old):]
                count += 1
    if count:
        path.write_text('\n'.join(lines), encoding='utf-8')
    return count


def _js_replace(path: Path, old: str, new: str) -> int:
    """Tree-sitter identifier replacement for JS/TS."""
    from tree_sitter import Parser

    from .jslang import language_for

    parser = Parser(language_for(path.suffix))
    source = path.read_text(encoding='utf-8', errors='replace')
    try:
        tree = parser.parse(source.encode('utf-8'))
    except Exception:
        return 0
    edits: list[tuple[int, int]] = []

    def walk(node):
        if node.type == 'identifier' and node.text.decode() == old:
            edits.append((node.start_byte, node.end_byte))
        for child in node.children:
            walk(child)

    walk(tree.root_node)
    # dedupe overlapping (child scopes may report the same span)
    edits = sorted(set(edits))
    if not edits:
        return 0
    data = source.encode('utf-8')
    for start, end in sorted(edits, reverse=True):
        data = data[:start] + new.encode('utf-8') + data[end:]
    path.write_text(data.decode('utf-8'), encoding='utf-8')
    return len(edits)


def build_refactor_toolset(
    workdir: Path, approvals=None, on_edit: Callable[[dict], None] | None = None
) -> FunctionToolset:
    """The `rename_symbol` tool: safe project-wide symbol rename.

    Orphan-toolsets guard: a mass rename mutates many files, so it is gated
    through the approval policy exactly like other file mutations, and every
    modified file reports one EDIT_APPLIED event (checkpoints/trace/UI).
    """

    async def rename_symbol(old_name: str, new_name: str) -> str:
        """Rename a function or class across every project file. Reports the
        number of replacements per language."""
        if not old_name or not new_name or old_name == new_name:
            raise ModelRetry('Provide distinct non-empty old_name and new_name.')
        command = f'rename-symbol {old_name} -> {new_name}'
        if approvals is not None:
            from .approvals import DENIED, NEEDS_GATE
            from .tools import _resolve_gate

            decision = approvals.decide(command)
            if decision in (NEEDS_GATE, DENIED):
                await _resolve_gate(approvals, command, always=decision == DENIED)
        total = {'python': 0, 'js': 0}
        for f in _iter_source(Path(workdir)):
            if f.suffix == '.py':
                count = _python_replace(f, old_name, new_name)
                total['python'] += count
            elif f.suffix in JS_EXTENSIONS:
                count = _js_replace(f, old_name, new_name)
                total['js'] += count
            else:
                continue
            if count and on_edit is not None:
                on_edit({
                    'type': 'EDIT_APPLIED', 'kind': 'rename',
                    'path': f.relative_to(Path(workdir)).as_posix(),
                    'before': old_name, 'after': new_name,
                })
        if total['python'] == 0 and total['js'] == 0:
            raise ModelRetry(
                f'No occurrences of {old_name!r} found to rename. '
                'Check the spelling with grep first.'
            )
        # Files of other full-support languages that mention the old name but
        # are not changed (no tree-sitter rename support for them).
        not_changed = []
        for f in _other_full_files(Path(workdir)):
            text = f.read_text(encoding='utf-8', errors='replace')
            if re.search(rf'\b{re.escape(old_name)}\b', text):
                not_changed.append(f.relative_to(Path(workdir)).as_posix())

        result = (
            f'Renamed {old_name!r} → {new_name!r}: '
            f"{total['python'] + total['js']} replacements."
        )
        if not_changed:
            result += (
                f' Files of other supported languages not changed: '
                f'{", ".join(sorted(not_changed))}.'
            )
        return result

    return FunctionToolset([rename_symbol])
