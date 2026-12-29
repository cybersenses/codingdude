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
"""Does the project's Python still load? Answered without a model (R111).

A change that renames or removes something can break a file nobody touched. On
ticket 374 four correct edits left `delegation.py` importing a name that was
gone; the tests that ran never imported it, and two of four models reported the
work as done.

The answer comes from reading the source, not from importing it: importing runs
code, and a project's scripts may do anything. So this finds a file that does
not parse and an import of something the project no longer has. It does not find
what only fails while running, such as a missing attribute (`tools.gone`).

Only what is *new* counts: callers compare with the answer from before the
change, so what a project already had, or what this misreads, is never blamed.
"""

from __future__ import annotations

import ast
import subprocess
import warnings
from collections.abc import Iterator
from pathlib import Path

#: Above this the check is skipped: it reads every file twice in a run.
MAX_FILES = 5_000
#: How many problems one message names.
SHOWN = 10

#: What every module has without binding it.
_ALWAYS = frozenset({
    '__name__', '__file__', '__doc__', '__package__', '__path__', '__spec__',
    '__loader__', '__builtins__', '__dict__', '__annotations__'})
_IMPORT_ERRORS = frozenset({
    'ImportError', 'ModuleNotFoundError', 'Exception', 'BaseException'})


def python_files(workdir: Path) -> list[Path] | None:
    """The project's own Python files; None without git, or when too many."""
    try:
        out = subprocess.run(
            ['git', 'ls-files', '-z', '--cached', '--others',
             '--exclude-standard', '--', '*.py'],
            cwd=workdir, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    names = {n for n in out.stdout.decode('utf-8', 'replace').split('\0') if n}
    files = [workdir / name for name in sorted(names)]
    return [f for f in files if f.is_file()] if len(files) <= MAX_FILES else None


class _Module:
    """What one file binds at its top level, and what it imports."""

    def __init__(self, tree: ast.Module):
        self.names: set[str] = set()
        #: True when it may hold names this cannot see.
        self.open = False
        self.imports: list[tuple[ast.Import | ast.ImportFrom, bool]] = []
        self._bind(tree.body)
        self._walk(tree, optional=False)
        if '__getattr__' in self.names:
            self.open = True

    def _bind(self, body: list[ast.stmt]) -> None:
        for node in body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                self.names.add(node.name)
                continue
            if isinstance(node, ast.Import | ast.ImportFrom):
                for alias in node.names:
                    if alias.name == '*':
                        self.open = True
                    elif alias.asname or isinstance(node, ast.ImportFrom):
                        self.names.add(alias.asname or alias.name)
                    else:
                        self.names.add(alias.name.split('.')[0])
                continue
            for child in ast.walk(node):
                if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                    self.names.add(child.id)
                elif isinstance(child, ast.MatchAs | ast.MatchStar) and child.name:
                    self.names.add(child.name)
            for block in ('body', 'orelse', 'finalbody'):
                self._bind(getattr(node, block, None) or [])
            for part in [*getattr(node, 'handlers', []), *getattr(node, 'cases', [])]:
                self._bind(part.body)

    def _walk(self, node: ast.AST, optional: bool) -> None:
        for child in ast.iter_child_nodes(node):
            guarded = optional
            if isinstance(node, ast.Try) and child in node.body:
                guarded = optional or any(_catches_import(h) for h in node.handlers)
            if isinstance(child, ast.Import | ast.ImportFrom):
                self.imports.append((child, guarded))
            elif isinstance(child, ast.Global):
                self.names.update(child.names)
            elif (isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
                  and child.func.id in ('globals', 'setattr', 'exec')):
                self.open = True
            self._walk(child, guarded)


def _catches_import(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return True
    return any(isinstance(n, ast.Name) and n.id in _IMPORT_ERRORS
               for n in ast.walk(handler.type))


def _dotted(path: Path) -> str:
    """The name a file is imported by: its packages, up to the first folder that
    is not one."""
    parts = [] if path.name == '__init__.py' else [path.stem]
    folder = path.parent
    while (folder / '__init__.py').is_file():
        parts.insert(0, folder.name)
        folder = folder.parent
    return '.'.join(parts)


class _Project:
    def __init__(self, files: list[Path]):
        self.modules: dict[Path, _Module] = {}
        self.syntax: dict[Path, str] = {}
        self.by_name: dict[str, list[Path]] = {}
        for path in files:
            self.by_name.setdefault(_dotted(path), []).append(path)
            try:
                with warnings.catch_warnings():
                    # An odd escape in a string is not this check's business.
                    warnings.simplefilter('ignore')
                    self.modules[path] = _Module(ast.parse(path.read_bytes()))
            except OSError:
                continue
            except (SyntaxError, ValueError, RecursionError) as exc:
                self.syntax[path] = (
                    f'line {exc.lineno}: {exc.msg}' if isinstance(exc, SyntaxError)
                    else str(exc))

    def broken(self, path: Path) -> Iterator[str]:
        """What `path` imports that the project does not have."""
        if path in self.syntax:
            yield f'does not parse, {self.syntax[path]}'
            return
        module = self.modules.get(path)
        for node, optional in module.imports if module else []:
            if optional:
                continue
            if isinstance(node, ast.ImportFrom):
                yield from self._from(path, node)
            else:
                for alias in node.names:
                    if self._missing(alias.name):
                        yield f'imports `{alias.name}`, which is not in the project'

    def _from(self, path: Path, node: ast.ImportFrom) -> Iterator[str]:
        said = '.' * node.level + (node.module or '')
        if node.level:
            folder = path.parent
            for _ in range(node.level - 1):
                folder = folder.parent
            for part in (node.module or '').split('.') if node.module else []:
                folder = folder / part
            targets = [f for f in (folder.with_suffix('.py') if node.module else None,
                                   folder / '__init__.py') if f and f.is_file()]
            if not targets and not folder.is_dir():
                if not _native(folder):
                    yield f'imports from `{said}`, which is not in the project'
                return
        else:
            if self._missing(said):
                yield f'imports from `{said}`, which is not in the project'
                return
            targets = self.by_name.get(said, [])
            folder = targets[0].parent if targets else path
        # Two files under one name, or one this did not read: not decidable here.
        if len(targets) != 1 or targets[0] not in self.modules:
            return
        target = self.modules[targets[0]]
        package = targets[0].name == '__init__.py'
        for alias in node.names:
            name = alias.name
            if (name == '*' or target.open or name in target.names or name in _ALWAYS
                    or package and _is_module(targets[0].parent / name)):
                continue
            yield f'imports `{name}` from `{said}`, which has no such name'

    def _missing(self, dotted: str) -> bool:
        """True when the project has the package but not this module in it."""
        if dotted in self.by_name or '.' not in dotted:
            return False
        parent, _, last = dotted.rpartition('.')
        owners = self.by_name.get(parent, [])
        if len(owners) != 1 or owners[0].name != '__init__.py':
            return self._missing(parent)
        return not _is_module(owners[0].parent / last)


def _native(path: Path) -> bool:
    """A compiled module or a stub in place of the source."""
    return any(path.parent.glob(f'{path.name}.*'))


def _is_module(path: Path) -> bool:
    return path.is_dir() or _native(path)


def import_problems(workdir: Path) -> frozenset[str] | None:
    """Every file that cannot load, as `path: why`; None when nobody can say."""
    files = python_files(workdir)
    if files is None:
        return None
    project = _Project(files)
    return frozenset(
        f'{path.relative_to(workdir).as_posix()}: {why}'
        for path in files for why in project.broken(path))


def new_problems(
    before: frozenset[str] | None, after: frozenset[str] | None,
) -> list[str]:
    """What a change broke. Empty when either side is unknown."""
    if before is None or after is None:
        return []
    return sorted(after - before)


def listed(problems: list[str]) -> str:
    """The problems as a list a model or a person can work through."""
    more = len(problems) - SHOWN
    return '\n'.join([f'- {p}' for p in problems[:SHOWN]]
                     + ([f'- and {more} more'] if more > 0 else []))
