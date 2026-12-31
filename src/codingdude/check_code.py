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
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""check_code runs the linter and type checker the project itself uses."""

import shutil
import sys
from pathlib import Path

from pydantic_ai.toolsets import FunctionToolset

from codingdude.tools import run_captured, skip_dir

# (report label, argv, config patterns, pyproject [tool.X] section name).
# The patterns are matched as plain names or globs in the folder; pyproject.toml
# is checked for a [tool.X] section instead of a config file.
CHECKERS: list[tuple[str, list[str], list[str], str]] = [
    ('ruff', ['ruff', 'check', '--output-format', 'concise'], ['ruff.toml', '.ruff.toml'], 'ruff'),
    ('mypy', ['mypy'], ['mypy.ini'], 'mypy'),
    ('pyright', ['pyright'], ['pyrightconfig.json'], 'pyright'),
    ('eslint', ['eslint', '.'], ['eslint.config.*', '.eslintrc*'], ''),
    ('tsc', ['tsc', '--noEmit'], ['tsconfig.json'], ''),
    ('cargo', ['cargo', 'check'], ['Cargo.toml'], ''),
    ('go vet', ['go', 'vet', './...'], ['go.mod'], ''),
    ('dotnet build', ['dotnet', 'build'], ['*.csproj', '*.sln'], ''),
    ('phpstan analyse', ['phpstan', 'analyse'], ['phpstan.neon*'], ''),
]

MAX_OUTPUT = 3000
MAX_TOTAL = 7000


def find_program(workdir: Path, name: str) -> str | None:
    """Locate ``name``: the project's own .venv first, then node_modules/.bin,
    then PATH, then the folder of sys.executable."""
    venv = workdir / '.venv' / ('Scripts' if sys.platform == 'win32' else 'bin')
    # `which` also knows .cmd, the form npm gives its programs on Windows.
    for folder in (venv, workdir / 'node_modules' / '.bin', None,
                   Path(sys.executable).parent):
        found = shutil.which(name, path=str(folder) if folder else None)
        if found:
            return found
    return None


def _set_up(folder: Path, patterns: list[str], section: str) -> bool:
    """Is a checker set up in *folder*: a config file, or a [tool.X] section."""
    if any(any(folder.glob(p)) for p in patterns):
        return True
    pyproject = folder / 'pyproject.toml'
    if pyproject.is_file():
        text = pyproject.read_text(encoding='utf-8', errors='replace')
        if not section:
            return False
        return f'[tool.{section}]' in text
    return False


def build_check_toolset(workdir: Path) -> FunctionToolset:

    async def check_code() -> str:
        """Run the linters and type checkers the project has set up, read-only."""
        lines: list[str] = []

        folders = [workdir]
        for sub in sorted(workdir.iterdir()):
            if sub.is_dir() and not skip_dir(sub.name):
                folders.append(sub)

        for folder in folders:
            for label, argv, patterns, section in CHECKERS:
                if not _set_up(folder, patterns, section):
                    continue
                prefix = f'{folder.name}/' if folder != workdir else ''

                program = find_program(folder, argv[0]) or find_program(workdir, argv[0])
                if program is None:
                    lines.append(f'{prefix}{label}: not installed')
                    continue

                cap = await run_captured([program, *argv[1:]], cwd=folder, timeout=300)
                if cap is None:
                    lines.append(f'{prefix}{label}: timed out')
                    continue
                if cap.code == 0:
                    lines.append(f'{prefix}{label}: no problems')
                else:
                    lines.append(f'{prefix}{label}: {cap.combined[:MAX_OUTPUT]}')

        if not lines:
            return 'no linter or type checker is set up in this project'

        return '\n'.join(lines)[:MAX_TOTAL]

    return FunctionToolset([check_code])
