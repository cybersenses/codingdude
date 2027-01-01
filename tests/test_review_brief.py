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
"""R118 #499: review of an empty diff in a git workdir refuses; non-git still reviews."""

import os
import subprocess  # nosec B404 - git in a temp fixture repo, fixed argv
from pathlib import Path

from helpers import scripted
from pydantic_ai.messages import ModelResponse, TextPart

from codingdude.db import Database
from codingdude.planning import _review_impl


def git(workdir: Path, *args: str) -> str:
    return subprocess.run(  # nosec B603 B607 - fixed argv, no shell
        ['git', *args], cwd=workdir, check=True, capture_output=True, text=True,
        env={**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t',
             'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'},
    ).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    remote = tmp_path / 'remote.git'
    subprocess.run(  # nosec B603 B607 - fixed argv, no shell
        ['git', 'init', '--bare', '-b', 'main', str(remote)], check=True,
    )
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init', '-b', 'main')
    git(repo, 'config', 'user.name', 'test')
    git(repo, 'config', 'user.email', 'test@test')
    (repo / 'a.py').write_text('def a():\n    return 1\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'init')
    git(repo, 'remote', 'add', 'origin', str(remote))
    git(repo, 'push', 'origin', 'main')
    git(repo, 'fetch', 'origin')
    return repo


def _model(called: dict):
    def fn(messages, info):
        called['called'] = True
        return ModelResponse(parts=[TextPart(content='CLEAN')])
    return scripted(fn)


async def test_git_repo_with_no_changes_refuses(home, tmp_path):
    repo = _repo(tmp_path)
    db = Database.connect(home)
    sid = db.create_session(repo)
    called = {'called': False}
    model = _model(called)
    findings = await _review_impl(db, sid, model, checklist='', plan=None)
    assert findings.startswith('REVIEW FAILED')
    assert 'no diff to review' in findings
    assert not called['called']


async def test_git_repo_with_real_change_reviews(home, tmp_path):
    repo = _repo(tmp_path)
    (repo / 'b.py').write_text('def b():\n    return 2\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'change')
    db = Database.connect(home)
    sid = db.create_session(repo)
    called = {'called': False}
    model = _model(called)
    findings = await _review_impl(db, sid, model, checklist='', plan=None)
    assert findings == ''
    assert called['called']


async def test_plain_non_git_directory_reviews(home, tmp_path):
    plain = tmp_path / 'plain'
    plain.mkdir()
    (plain / 'a.py').write_text('def a():\n    return 1\n')
    db = Database.connect(home)
    sid = db.create_session(plain)
    called = {'called': False}
    model = _model(called)
    findings = await _review_impl(db, sid, model, checklist='', plan=None)
    assert findings == ''
    assert called['called']
