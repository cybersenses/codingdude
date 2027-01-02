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
"""The short route for a small change (#507).

Small is decided from git, the related tests really run, and a push that skips
the review carries exactly the content that passed.
"""

import asyncio
import os
import subprocess  # nosec B404 - git in a temp fixture repo, fixed argv
from pathlib import Path

import pytest
from pydantic_ai import ModelRetry

from codingdude import covering, short_route
from codingdude.approvals import ApprovalPolicy
from codingdude.execution import content_tree
from codingdude.guidance import short_route_block
from codingdude.tools import build_git_toolset

GOOD = 'def a():\n    return 1 + 0\n'


def git(workdir: Path, *args: str) -> str:
    return subprocess.run(  # nosec B603 B607 - fixed argv, no shell
        ['git', *args], cwd=workdir, check=True, capture_output=True, text=True,
        env={**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t',
             'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'},
    ).stdout.strip()


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A published project on branch `work`, without a quick check of its own."""
    covering.reset_memo()
    remote = tmp_path / 'remote.git'
    git(tmp_path, 'init', '--bare', '-b', 'main', str(remote))
    git(tmp_path, 'init', '-b', 'main', 'repo')
    repo = tmp_path / 'repo'
    (repo / 'tests').mkdir()
    (repo / 'a.py').write_text('def a():\n    return 1\n')
    (repo / 'lonely.py').write_text('X = 1\n')
    (repo / 'tests' / 'test_a.py').write_text(
        'import sys\nfrom pathlib import Path\n\n'
        'sys.path.insert(0, str(Path(__file__).parents[1]))\n'
        'from a import a\n\n\ndef test_a():\n    assert a() == 1\n')
    git(repo, 'config', 'user.name', 'test')
    git(repo, 'config', 'user.email', 'test@test')
    git(repo, 'config', 'core.autocrlf', 'false')
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'init')
    git(repo, 'remote', 'add', 'origin', str(remote))
    git(repo, 'push', 'origin', 'main')
    git(repo, 'checkout', '-b', 'work')
    return repo


def call(repo: Path, name: str, **kwargs) -> str:
    tools = build_git_toolset(repo, ApprovalPolicy(yolo=True))
    return asyncio.run(tools.tools[name].function(**kwargs))


def route(repo: Path) -> short_route.Route:
    tree = content_tree(str(repo))
    assert tree
    return short_route.measure(repo, tree)


def put(repo: Path, rel: str, text: str) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text)


def test_a_small_change_is_finished_and_pushed_without_a_review(repo: Path) -> None:
    put(repo, 'a.py', GOOD)
    answer = call(repo, 'finish_small_change')
    assert answer.startswith('short route: 1 source file(s), 2 changed line(s)')
    assert 'covering tests: passed (1 files)' in answer
    call(repo, 'git_commit', message='small')
    pushed = call(repo, 'git_push', branch='work')
    assert 'no review round' in pushed and 'POST-PUSH REVIEW' not in pushed
    assert git(repo, 'rev-parse', 'origin/work') == git(repo, 'rev-parse', 'HEAD')


def test_a_red_test_is_not_finished(repo: Path) -> None:
    put(repo, 'a.py', 'def a():\n    return 2\n')
    answer = call(repo, 'finish_small_change')
    assert answer.startswith('not finished, the check is red')
    call(repo, 'git_commit', message='red')
    with pytest.raises(ModelRetry, match='has not passed here'):
        call(repo, 'git_push', branch='work')


def test_committing_without_the_compiled_files_keeps_the_pass(repo: Path) -> None:
    put(repo, 'a.py', GOOD)
    call(repo, 'finish_small_change')
    git(repo, 'commit', '-m', 'small', 'a.py')
    assert short_route.push_objection(repo, 'origin', 'work') is None


def test_an_edit_after_the_pass_voids_it(repo: Path) -> None:
    put(repo, 'a.py', GOOD)
    assert call(repo, 'finish_small_change').startswith('short route')
    put(repo, 'a.py', GOOD + '# more\n')
    call(repo, 'git_commit', message='more')
    with pytest.raises(ModelRetry, match='not the content'):
        call(repo, 'git_push', branch='work')


def test_work_that_grew_over_several_commits_takes_the_full_route(repo: Path) -> None:
    put(repo, 'a.py', GOOD)
    assert call(repo, 'finish_small_change').startswith('short route')
    call(repo, 'git_commit', message='one')
    for name in ('b.py', 'c.py', 'd.py'):
        put(repo, name, 'X = 1\n')
    call(repo, 'git_commit', message='two')
    answer = call(repo, 'finish_small_change')
    assert answer.startswith('full route: 4 source files changed, the limit is 3')
    with pytest.raises(ModelRetry, match='no pre-push review'):
        call(repo, 'git_push', branch='work')


def test_only_the_checked_out_branch_on_origin_is_covered(repo: Path) -> None:
    put(repo, 'a.py', GOOD)
    call(repo, 'finish_small_change')
    call(repo, 'git_commit', message='small')
    assert short_route.push_objection(repo, 'origin', 'work') is None
    assert 'not the branch' in (short_route.push_objection(repo, 'origin', 'main') or '')
    assert 'not fork' in (short_route.push_objection(repo, 'fork', 'work') or '')


def test_source_without_a_test_is_not_finished(repo: Path) -> None:
    put(repo, 'lonely.py', 'X = 2\n')
    assert 'no test covers lonely.py' in call(repo, 'finish_small_change')


def test_a_deleted_source_file_takes_the_full_route(repo: Path) -> None:
    (repo / 'lonely.py').unlink()
    assert call(repo, 'finish_small_change').startswith('full route: lonely.py was deleted')


def test_documents_and_styles_need_no_test(repo: Path) -> None:
    put(repo, 'README.md', 'x\n' * 500)
    put(repo, 'site.css', 'a { color: red }\n')
    assert call(repo, 'finish_small_change').startswith('short route: 1 source file(s)')


def test_the_declared_quick_check_runs_and_decides(repo: Path, monkeypatch) -> None:
    from codingdude.delegation_result import CommandEvidence

    put(repo, 'a.py', GOOD)
    ran: list[str] = []

    async def gate(workdir, command, timeout):
        ran.append(command)
        return CommandEvidence(command, 1, 'mypy: 1 error')

    monkeypatch.setattr(short_route, 'run_gate', gate)
    ok, answer = asyncio.run(short_route.finish(repo, 'quick'))
    assert ran == ['quick'] and not ok and 'mypy: 1 error' in answer


def test_a_whole_suite_default_is_not_the_quick_check(repo: Path) -> None:
    put(repo, 'pyproject.toml', '[project]\nname = "x"\n')
    assert short_route.project_gate(repo) == ''
    put(repo, '.codingdude.toml', '[fleet]\ngate = "make quick"\n')
    assert short_route.project_gate(repo) == 'make quick'


@pytest.mark.parametrize(('rel', 'short'), [
    ('src/login.py', False), ('src/userAuth.ts', False), ('app/db.py', False),
    ('src/codingdude/review_gate.py', False), ('tools/gate_lock.py', False),
    ('package.json', False), ('requirements-dev.txt', False),
    ('.github/workflows/ci.yml', False), ('AGENTS.md', False),
    ('src/author.py', True), ('game/gate.py', True), ('docs/security.md', True),
    ('tests/test_db.py', True), ('src/prompts/x.md', True),
])
def test_what_a_file_touches_decides_too(repo: Path, rel: str, short: bool) -> None:
    put(repo, rel, 'x\n')
    assert route(repo).short is short


def test_line_limit_counts_source_and_not_tests(repo: Path) -> None:
    put(repo, 'tests/test_b.py', 'X = 1\n' * 400)
    put(repo, 'b.py', 'X = 1\n' * short_route.MAX_LINES)
    assert route(repo).short
    put(repo, 'b.py', 'X = 1\n' * (short_route.MAX_LINES + 1))
    assert 'source lines changed' in route(repo).reason


def test_removing_tests_takes_the_full_route(repo: Path) -> None:
    put(repo, 'tests/test_a.py', '')
    assert 'more test lines were removed' in route(repo).reason


def test_compiled_files_do_not_count(repo: Path) -> None:
    put(repo, 'a.py', GOOD)
    for i in range(5):
        put(repo, f'__pycache__/m{i}.pyc', 'x')
    assert route(repo).short


def test_a_project_without_git_never_takes_it(tmp_path: Path) -> None:
    assert asyncio.run(short_route.finish(tmp_path, ''))[1].startswith('full route')


def test_a_local_project_is_measured_from_its_last_commit(tmp_path: Path) -> None:
    git(tmp_path, 'init', '-b', 'main')
    put(tmp_path, 'big.py', 'X = 1\n' * 500)
    git(tmp_path, 'add', '.')
    git(tmp_path, 'commit', '-m', 'init')
    put(tmp_path, 'small.py', 'X = 1\n')
    assert route(tmp_path).short


def test_the_agent_is_told_the_limits_the_code_enforces() -> None:
    text = short_route_block()
    assert f'{short_route.MAX_FILES} source files and {short_route.MAX_LINES} ' in text
    assert 'finish_small_change' in text


def test_a_screen_test_runs_in_the_folder_of_its_package(tmp_path: Path) -> None:
    put(tmp_path, 'frontend/package.json', '{}')
    assert covering.test_folder(tmp_path, 'frontend/src/a.test.ts') == tmp_path / 'frontend'
    assert covering.test_folder(tmp_path, 'tests/test_a.py') == tmp_path
