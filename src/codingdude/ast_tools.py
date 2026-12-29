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
"""AST tools: find_definition / find_references for Python via tree-sitter."""

import os
from collections.abc import Iterator
from pathlib import Path

from pydantic_ai import ModelRetry
from pydantic_ai.toolsets import FunctionToolset

from .tools import skip_dir

MAX_RESULTS = 50


def _resolve_contained(workdir: Path, path: str) -> Path:
    """Containment-checked resolution - symlink-safe, Workdir-confined."""
    root_r = workdir.resolve()
    target = (root_r / path).resolve()
    try:
        target.relative_to(root_r)
    except ValueError:
        raise ModelRetry(
            f'Path {path!r} is outside the Workdir. '
            'Only paths inside the Workdir are accessible.'
        ) from None
    return target


def _files_below(target: Path) -> Iterator[Path]:
    """The project's files under a directory, in order.

    Pruned before descending: listing the installed packages only to leave them
    out took 11 s a lookup here, and every subagent's copy has its own set.
    """
    for dirpath, dirnames, filenames in os.walk(target):
        dirnames[:] = sorted(d for d in dirnames if not skip_dir(d))
        for name in sorted(filenames):
            yield Path(dirpath, name)


def _python_files(workdir: Path, path: str = "."):
    target = _resolve_contained(workdir, path)
    if target.is_file():
        yield target
        return
    for f in _files_below(target):
        if f.suffix == '.py':
            yield f


def _parse(source: bytes):
    import tree_sitter_python
    from tree_sitter import Language, Parser

    parser = Parser(Language(tree_sitter_python.language()))
    return parser.parse(source)


def _walk(node):
    yield node
    for child in node.children:
        yield from _walk(child)


def reading_tools(workdir: Path) -> list:
    """What every reading subagent has: the files, and where a symbol lives and
    is used. Both read the files themselves, so they are right in a subagent's own
    copy, where a CodeGraph index of the main tree is not."""
    from .tools import build_toolset

    return [build_toolset(workdir, read_only=True), navigation(workdir)]


def navigation(workdir: Path):
    return build_ast_toolset(workdir).filtered(
        lambda ctx, tool: tool.name in (
            'find_definition', 'find_references', 'call_graph', 'impact',
        ))


def build_ast_toolset(workdir: Path) -> FunctionToolset:
    """AST-accurate navigation: Python via its own path, all other registered
    languages via the langs registry; graceful degradation elsewhere."""

    _IDENT_TYPES = frozenset(
        {
            'identifier',
            'property_identifier',
            'type_identifier',
            'field_identifier',
            'class_name',
            'id_name',
            # PHP symbol names are plain `name` nodes; bash command names are
            # `word` nodes (accepted only when they name a command).
            'name',
            'word',
        }
    )

    def _check_python(path: str) -> None:
        target = (workdir / path).resolve()
        if target.is_file() and target.suffix != '.py':
            raise ModelRetry(
                f'{path} is not a Python file. AST tools support Python and '
                'registered languages; use grep for other file types.'
            )

    def _nav_spec_for(target: Path):
        """Registry spec for navigation-only suffixes, else None."""
        from codingdude.langs import spec_for

        suffix = target.suffix.lower() if target.is_file() else ''
        spec = spec_for(suffix) if suffix else None
        return spec if spec is not None and spec.navigation_only else None

    def _nav_files(path: str = '.'):
        """All navigation-only files under path, sorted."""
        from codingdude.langs import NAV_SUFFIXES

        target = _resolve_contained(workdir, path)
        if target.is_file():
            yield target
            return
        for f in _files_below(target):
            if f.suffix.lower() in NAV_SUFFIXES:
                yield f

    def _registered_files(path: str = '.'):
        """Files with registered (non-Python, non-navigation) suffixes."""
        from codingdude.langs import spec_for

        target = _resolve_contained(workdir, path)
        if target.is_file():
            yield target
            return
        for f in _files_below(target):
            spec = spec_for(f.suffix.lower())
            if (
                spec is None
                or spec.navigation_only
                or f.suffix.lower() == '.py'
            ):
                continue
            yield f

    def _parse_generic(source: bytes, spec):
        from tree_sitter import Parser

        return Parser(spec.grammar).parse(source)

    def find_definition(symbol: str, path: str = '.') -> str:
        """Locate where a function/class is defined (file:line)."""
        from codingdude.langs import spec_for
        from codingdude.tsedit import _collect, nav_symbols

        target = _resolve_contained(workdir, path)
        nav_spec = _nav_spec_for(target)
        if nav_spec is not None:
            rel = target.relative_to(workdir)
            for name, line in nav_symbols(target.read_bytes(), nav_spec):
                if name == symbol or name.lstrip('.#') == symbol:
                    return f'definition: {rel}:{line}: {symbol}'
            return f'(no definition of {symbol!r} found)'

        results: list[str] = []
        for f in _registered_files(path):
            spec = spec_for(f.suffix.lower())
            if spec is None or spec.navigation_only:
                continue
            source = f.read_bytes()
            if symbol.rsplit('.', 1)[-1].encode() not in source:
                continue
            rel = f.relative_to(workdir)
            for name, info in _collect(source, spec).items():
                if name == symbol or name.rsplit('.', 1)[-1] == symbol:
                    line = source[: info.start_byte].count(b'\n') + 1
                    results.append(f'definition: {rel}:{line}: {name}')
                    if len(results) >= MAX_RESULTS:
                        break
            if len(results) >= MAX_RESULTS:
                break
        if results:
            return '\n'.join(results)

        _check_python(path)
        results = []
        for f in _python_files(workdir, path):
            source = f.read_bytes()
            if symbol.encode() not in source:
                continue
            tree = _parse(source)
            for node in _walk(tree.root_node):
                if node.type in ('function_definition', 'class_definition'):
                    name_node = node.child_by_field_name('name')
                    if name_node and name_node.text == symbol.encode():
                        rel = f.relative_to(workdir)
                        line = node.start_point[0] + 1
                        results.append(f'definition: {rel}:{line}: {symbol}')
                        if len(results) >= MAX_RESULTS:
                            break
            if len(results) >= MAX_RESULTS:
                break
        return '\n'.join(results) or f'(no definition of {symbol!r} found)'

    def find_references(symbol: str, path: str = '.') -> str:
        """Find usages of a symbol (imports, calls, names) across files."""
        from codingdude.langs import spec_for
        from codingdude.tsedit import _is_symbol, _name_node

        results: list[str] = []
        for f in _registered_files(path):
            spec = spec_for(f.suffix.lower())
            if spec is None or spec.navigation_only or f.suffix.lower() == '.py':
                continue  # Python files are handled by the Python loop below
            source = f.read_bytes()
            if symbol.encode() not in source:
                continue
            rel = f.relative_to(workdir)
            tree = _parse_generic(source, spec)
            # Byte positions of definition name nodes, so the definition itself
            # is never reported as a reference (in C/C++ it sits in a
            # declarator chain, in Odin as the first identifier of the
            # declaration — `_name_node` finds it in every grammar).
            def_names = set()
            for node in _walk(tree.root_node):
                if _is_symbol(node, spec) or node.type == 'variable_declarator':
                    name_node = _name_node(node, spec)
                    if name_node is not None:
                        def_names.add(name_node.start_byte)
            for node in _walk(tree.root_node):
                if node.type not in _IDENT_TYPES:
                    continue
                if node.text is None or node.text != symbol.encode():
                    continue
                # For shell, `word` is a name only as a command's name.
                if node.type == 'word' and (
                    node.parent is None or node.parent.type != 'command_name'
                ):
                    continue
                if node.start_byte in def_names:
                    continue  # the definition itself, not a reference
                line = node.start_point[0] + 1
                results.append(f'reference: {rel}:{line}')
                if len(results) >= MAX_RESULTS:
                    break
            if len(results) >= MAX_RESULTS:
                break

        from codingdude.tsedit import nav_symbols

        for f in _nav_files(path):
            spec = spec_for(f.suffix.lower())
            if spec is None or not spec.navigation_only:
                continue
            for name, line in nav_symbols(f.read_bytes(), spec):
                if name == symbol or name.lstrip('.#') == symbol:
                    results.append(f'reference: {f.relative_to(workdir)}:{line}')
                    if len(results) >= MAX_RESULTS:
                        break
            if len(results) >= MAX_RESULTS:
                break

        for f in _python_files(workdir, path):
            if f.suffix != '.py':
                continue
            source = f.read_bytes()
            if symbol.encode() not in source:
                continue
            lines = source.splitlines()
            tree = _parse(source)
            for node in _walk(tree.root_node):
                if node.type != 'identifier' or node.text != symbol.encode():
                    continue
                parent = node.parent
                if parent and parent.type in (
                    'function_definition',
                    'class_definition',
                ) and parent.child_by_field_name('name') == node:
                    continue  # the definition itself, not a reference
                rel = f.relative_to(workdir)
                line = node.start_point[0] + 1
                text = lines[line - 1].decode('utf-8', 'replace').strip()
                results.append(f'reference: {rel}:{line}: {text[:120]}')
                if len(results) >= MAX_RESULTS:
                    break
            if len(results) >= MAX_RESULTS:
                break
        return '\n'.join(results) or f'(no references to {symbol!r} found)'

    def list_languages() -> str:
        """List supported languages: full AST tool support vs navigation-only,
        plus the tree-sitter-language-pack coverage."""
        from codingdude.langs import (
            PINNED_FULL_SUFFIXES,
            PINNED_NAV_SUFFIXES,
            supported_languages,
        )

        info = supported_languages()
        pack = sorted(str(x) for x in info['pack_languages'])  # type: ignore[union-attr,attr-defined]
        total = int(info['pack_manifest_total'])  # type: ignore[arg-type,call-overload]
        lines = [
            'Full support (find_definition/find_references/edits): '
            + ', '.join(sorted(PINNED_FULL_SUFFIXES)),
            'Navigation-only (find_definition on symbols/keys): '
            + ', '.join(sorted(PINNED_NAV_SUFFIXES)),
            f'Further languages ({len(pack)} of {total} in the tree-sitter '
            'language pack): parseable, no definitions or references.',
        ]
        return '\n'.join(lines)

    def call_graph(path: str) -> str:
        """Call graph of one file: one `caller -> callee` line per edge, then
        the functions nobody calls. Covers Python, JavaScript and TypeScript."""
        from .callgraph import build_call_graph

        target = _resolve_contained(workdir, path)
        if not target.is_file():
            raise ModelRetry(f'no file at {path!r}')
        try:
            graph = build_call_graph(target)
        except ValueError as exc:
            raise ModelRetry(f'{path} is not a supported file: {exc}') from None

        names = {node['id']: node['name'] for node in graph['nodes']}
        lines = [
            f'{names.get(a, a)} -> {names.get(b, b)}' for a, b in graph['edges']
        ]
        orphans = [
            names.get(node['id'], node['id'])
            for node in graph['nodes']
            if node['orphan']
        ]
        if orphans:
            lines.append('nobody in this file calls: ' + ', '.join(orphans))
        return '\n'.join(lines) or f'no functions in {path}'

    def impact(paths: list[str]) -> str:
        """Which files use each given file — reverse dependency edges. One
        line per file, or that none was found. Covers Python, JavaScript and
        TypeScript."""
        from .impact import impact_graph

        for p in paths:
            target = _resolve_contained(workdir, p)
            if not target.is_file():
                raise ModelRetry(f'no file at {p!r}')

        graph = impact_graph(workdir, paths)
        lines = [
            f'{edge["path"]} is used by: {", ".join(edge["dependents"])}'
            for edge in graph['edges']
        ]
        orphans = graph['orphans']
        if orphans:
            lines.append('none found: ' + ', '.join(orphans))
        return '\n'.join(lines) or 'no dependencies found'

    return FunctionToolset([find_definition, find_references, list_languages,
                           call_graph, impact])
