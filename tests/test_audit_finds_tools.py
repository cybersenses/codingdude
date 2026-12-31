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
"""dependency_audit finds the tools that are there (npm.cmd, CodingDude's own pip-audit)."""

import json
import sys
from pathlib import Path

import pytest

from codingdude import tools
from codingdude.tools import build_audit_toolset


@pytest.fixture
def ran(monkeypatch):
    """Every command the audit starts, with its environment; nothing really runs."""
    calls = []

    async def fake(argv, *, cwd, timeout, env=None, **kw):
        calls.append((list(argv), env))
        out = json.dumps({'metadata': {'vulnerabilities': {'total': 0}}})
        return tools.Captured(code=0, stdout=out if 'audit' in argv else
                              'No known vulnerabilities found', stderr='')

    monkeypatch.setattr(tools, 'run_captured', fake)
    return calls


async def audit(path):
    return await build_audit_toolset(path).tools['dependency_audit'].function()


async def test_npm_is_started_by_its_full_path(ran, tmp_path, monkeypatch):
    monkeypatch.setattr(tools.shutil, 'which', lambda name, **k: f'C:/node/{name}.cmd')
    (tmp_path / 'package.json').write_text('{}')
    assert 'npm audit: 0 vulnerabilities' in await audit(tmp_path)
    assert ran[0][0] == ['C:/node/npm.cmd', 'audit', '--json']


async def test_npm_that_is_nowhere_is_reported(ran, tmp_path, monkeypatch):
    monkeypatch.setattr(tools.shutil, 'which', lambda name, **k: None)
    (tmp_path / 'package.json').write_text('{}')
    assert 'npm is not installed' in await audit(tmp_path)
    assert ran == []


async def test_codingdudes_own_pip_audit_checks_the_projects_environment(
        ran, tmp_path, monkeypatch):
    """Not on PATH, but next to the Python that runs CodingDude."""
    own = tmp_path / 'app'
    own.mkdir()
    exe = own / ('pip-audit.exe' if sys.platform == 'win32' else 'pip-audit')
    exe.write_text('')
    monkeypatch.setattr(tools.sys, 'executable', str(own / 'python.exe'))
    monkeypatch.setattr(tools.shutil, 'which', lambda name, path=None, **k: (
        str(exe) if path and Path(path) == own else None))
    project = tmp_path / 'project'
    python = project / '.venv' / ('Scripts/python.exe' if sys.platform == 'win32'
                                  else 'bin/python')
    python.parent.mkdir(parents=True)
    python.write_text('')
    (project / 'pyproject.toml').write_text('[project]\nname="x"\nversion="0"\n')
    assert 'no known vulnerabilities' in await audit(project)
    (argv, env), = ran
    assert Path(argv[0]) == exe
    assert Path(env['PIPAPI_PYTHON_LOCATION']) == python
    assert 'PATH' in {k.upper() for k in env}, 'the rest of the environment stays'
