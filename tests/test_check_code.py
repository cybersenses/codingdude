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
"""check_code runs the linter and type checker the project itself uses."""

import sys
from pathlib import Path

import pytest

from codingdude import check_code
from codingdude.check_code import build_check_toolset
from codingdude.tools import Captured


@pytest.fixture
def ran(monkeypatch):
    """Commands started, as (program name, arguments); each reports one problem."""
    calls = []

    async def fake(argv, *, cwd, timeout, **kw):
        name = Path(argv[0]).stem
        calls.append((name, list(argv[1:])))
        return Captured(code=1, stdout=f'{name} found something', stderr='')

    monkeypatch.setattr(check_code, 'run_captured', fake)
    monkeypatch.setattr(check_code, 'find_program', lambda workdir, name: f'/bin/{name}')
    return calls


async def check(path):
    return await build_check_toolset(path).tools['check_code'].function()


@pytest.mark.parametrize('files, programs', [
    ({'pyproject.toml': '[tool.ruff]\nline-length = 100\n[tool.mypy]\nstrict = false\n'}, ['ruff', 'mypy']),
    ({'ruff.toml': '', 'mypy.ini': '[mypy]\n'}, ['ruff', 'mypy']),
    ({'pyproject.toml': '[tool.pyright]\n'}, ['pyright']),
    ({'package.json': '{}', 'eslint.config.js': '', 'tsconfig.json': '{}'}, ['eslint', 'tsc']),
    ({'Cargo.toml': ''}, ['cargo']),
    ({'go.mod': ''}, ['go']),
    ({'app.csproj': ''}, ['dotnet']),
    ({'phpstan.neon': ''}, ['phpstan']),
])
async def test_what_the_project_has_set_up_is_run(ran, tmp_path, files, programs):
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    report = await check(tmp_path)
    assert [name for name, _ in ran] == programs
    for name in programs:
        assert f'{name} found something' in report


async def test_a_frontend_folder_is_checked_too(ran, tmp_path):
    (tmp_path / 'frontend').mkdir()
    (tmp_path / 'frontend' / 'tsconfig.json').write_text('{}')
    assert 'frontend' in await check(tmp_path)
    assert ran == [('tsc', ['--noEmit'])]


async def test_a_clean_project_and_one_without_checkers_say_so(ran, tmp_path, monkeypatch):
    assert 'no linter or type checker' in await check(tmp_path)

    async def clean(argv, **kw):
        return Captured(code=0, stdout='', stderr='')

    monkeypatch.setattr(check_code, 'run_captured', clean)
    (tmp_path / 'go.mod').write_text('')
    assert 'go vet: no problems' in await check(tmp_path)


async def test_a_checker_that_is_not_installed_is_named(ran, tmp_path, monkeypatch):
    monkeypatch.setattr(check_code, 'find_program', lambda workdir, name: None)
    (tmp_path / 'ruff.toml').write_text('')
    assert 'ruff: not installed' in await check(tmp_path)
    assert ran == []


async def test_long_output_is_cut(ran, tmp_path, monkeypatch):
    async def long(argv, **kw):
        return Captured(code=1, stdout='x' * 50_000, stderr='')

    monkeypatch.setattr(check_code, 'run_captured', long)
    (tmp_path / 'ruff.toml').write_text('')
    assert len(await check(tmp_path)) < 8_000


def test_the_projects_own_program_comes_first(tmp_path):
    folder = 'Scripts' if sys.platform == 'win32' else 'bin'
    name = 'ruff.exe' if sys.platform == 'win32' else 'ruff'
    own = tmp_path / '.venv' / folder / name
    own.parent.mkdir(parents=True)
    own.write_text('')
    own.chmod(0o755)
    assert Path(check_code.find_program(tmp_path, 'ruff')) == own
    assert check_code.find_program(tmp_path, 'surely-not-a-program') is None


def test_the_main_agent_has_it():
    from codingdude import plugins

    source = Path(plugins.__file__).read_text(encoding='utf-8')
    assert 'toolsets.append(build_check_toolset(ctx.workdir))' in source
