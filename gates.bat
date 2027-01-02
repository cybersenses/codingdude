@REM CodingDude — a personal coding agent.
@REM Copyright (C) 2025 Cyberflex (https://www.cyberflex.io)
@REM 
@REM This program is free software: you can redistribute it and/or modify
@REM it under the terms of the GNU Affero General Public License as published
@REM by the Free Software Foundation, either version 3 of the License, or
@REM (at your option) any later version.
@REM 
@REM This program is distributed in the hope that it will be useful,
@REM but WITHOUT ANY WARRANTY; without even the implied warranty of
@REM MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
@REM GNU Affero General Public License for more details.
@REM 
@REM You should have received a copy of the GNU Affero General Public License
@REM along with this program.  If not, see <https://www.gnu.org/licenses/>.
@echo off
rem Run quality gates from the project venv (ruff, mypy, pytest).
rem Usage: gates.bat          - ruff, mypy and the covering tests of changed files
rem        gates.bat --full [pytest args] - the whole suite on workers
rem        gates.bat tests/foo.py - pytest on specific paths only
setlocal
cd /d "%~dp0"

where uv >nul 2>nul || (echo [gates] uv not found - run setup-codingdude.bat first & exit /b 1)

rem #504: one gates run at a time on this PC; a second one waits here.
rem Not in a ( ) block: a bare "exit /b" there loses the code, and a red run
rem would end as green.
if defined CODEDUDE_GATES_HELD goto gates
uv run python tools\gate_lock.py "%~f0" %*
exit /b %ERRORLEVEL%

:gates

echo [gates] ruff ...
uv run ruff check src tests tools bench.py || goto failed
echo [gates] mypy ...
uv run mypy || goto failed
rem #503/#506: tools/gate_pytest.py owns the pytest invocation - the full suite on
rem PYTEST_WORKERS workers (default 4), named test files serially.
rem #496: with no arguments the local gate is the cheap one - ruff, mypy and the
rem covering tests of the files this tree changed. The full suite runs in CI;
rem --full is the explicit opt-in, and options such as -k keep its workers.
if "%~1"=="" goto changed
if "%~1"=="--full" goto full
echo [gates] pytest %* ...
uv run python tools\gate_pytest.py %*
exit /b %ERRORLEVEL%

:changed
echo [gates] pytest covering tests of the changed files ...
uv run python tools\gate_changed.py
exit /b %ERRORLEVEL%

:full
echo [gates] pytest %* ...
uv run python tools\gate_pytest.py %*
exit /b %ERRORLEVEL%

:failed
exit /b 1
