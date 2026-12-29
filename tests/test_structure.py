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
"""Tests for the project structure seam (R42 #95, #100 hardening)."""

from pathlib import Path

from codingdude.structure import project_structure


def _write(tmp_path: Path, rel: str, text: str) -> Path:
    p = tmp_path / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding='utf-8')
    return p


def test_python_symbols_with_lines(tmp_path):
    _write(tmp_path, 'm.py', 'class A:\n    def go(self):\n        pass\n')
    files = project_structure(tmp_path)['files']
    syms = {s['name']: s for s in files[0]['symbols']}
    assert syms['A']['kind'] == 'class' and syms['A']['line'] == 1
    assert syms['go']['kind'] == 'function' and syms['go']['line'] == 2


def test_js_arrow_functions_are_symbols_with_lines(tmp_path):
    _write(tmp_path, 'm.jsx', 'const App = () => 1;\nconst helper = () => 2;\n')
    files = project_structure(tmp_path)['files']
    syms = {s['name']: s for s in files[0]['symbols']}
    assert syms['App']['kind'] == 'const'
    assert syms['App']['line'] == 1
    assert syms['helper']['line'] == 2


def test_skip_dirs_and_non_source(tmp_path):
    _write(tmp_path, 'node_modules/pkg/x.js', 'function a() {}\n')
    _write(tmp_path, 'notes.txt', 'hello\n')
    assert project_structure(tmp_path)['files'] == []


def test_unparseable_python_yields_no_symbols_not_crash(tmp_path):
    _write(tmp_path, 'bad.py', 'def broken(:\n')
    files = project_structure(tmp_path)['files']
    assert files[0]['symbols'] == []


def test_the_overviews_reach_the_projects_own_code_and_skip_the_rest(tmp_path, monkeypatch):
    import os

    from codingdude.callgraph import build_module_graph
    from codingdude.repo_map import source_files

    for name in ('.worktrees/copy/a.py', '.venv/lib/b.py', 'node_modules/c.js', 'dist/d.js',
                 'src/app.py', 'web/ui.ts'):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text('x = 1\n')
    walked = []
    walk = os.walk
    monkeypatch.setattr(os, 'walk', lambda root: (
        walked.append(entry[0]) or entry for entry in walk(root)))
    assert [f.name for f in source_files(tmp_path, 9)] == ['app.py', 'ui.ts']
    assert len(walked) == 3, 'nothing skipped is descended into'
    assert len(source_files(tmp_path, 1)) == 1
    assert [f['path'] for f in project_structure(tmp_path)['files']] == ['src/app.py', 'web/ui.ts']
    assert len(build_module_graph(tmp_path)['nodes']) == 2
