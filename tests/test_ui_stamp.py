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
"""#382: a served bundle that predates the running commit must be detectable.

`frontend/dist` is gitignored and built on demand, so nothing tied the served
bundle to HEAD: its stamp went on naming an old commit until somebody rebuilt
by hand. `/health` reports the bundle's own stamp next to the server's sha, so
staleness is a field rather than an mtime investigation.
"""
import json

import pytest

from codingdude import server

STAMP = {'sha': 'abc1234', 'built_at': '2026-12-21T07:00:00Z'}
OLDER = {'sha': 'old0000', 'built_at': '2026-12-01T00:00:00Z'}


def _app_with_stamp(tmp_path, monkeypatch, stamp, head):
    """A throwaway bundle whose sidecar (and the running sha) the test picks."""
    from test_lane import _test_app

    dist = tmp_path / 'dist'
    dist.mkdir(parents=True, exist_ok=True)
    (dist / 'index.html').write_text('<!doctype html>', encoding='utf-8')
    if stamp is not None:
        (dist / 'build-stamp.json').write_text(json.dumps(stamp), encoding='utf-8')
    monkeypatch.setattr(server, '_frontend_dist', lambda: dist)
    monkeypatch.setattr(server, '_git_sha', lambda: head)
    monkeypatch.setattr(server, '_bundle_inputs_changed', lambda built: built != head)
    return _test_app(tmp_path)


def _health(tmp_path, monkeypatch, stamp, head):
    c, h = _app_with_stamp(tmp_path, monkeypatch, stamp, head)
    with c:
        return c.get('/health', headers=h).json()


def test_health_reports_the_bundle_stamp(tmp_path, monkeypatch):
    body = _health(tmp_path, monkeypatch, STAMP, 'abc1234')
    assert body['ui'] == {**STAMP, 'stale': False}


def test_a_bundle_built_before_the_running_commit_is_stale(tmp_path, monkeypatch):
    body = _health(tmp_path, monkeypatch, OLDER, 'abc1234')
    assert body['ui']['stale'] is True


def test_a_dirty_bundle_is_judged_on_its_base_sha(tmp_path, monkeypatch):
    body = _health(tmp_path, monkeypatch, {**STAMP, 'sha': 'abc1234-dirty'}, 'abc1234')
    assert body['ui'] == {**STAMP, 'sha': 'abc1234-dirty', 'stale': False}


def test_no_bundle_stamp_reports_nothing_rather_than_a_claim(tmp_path, monkeypatch):
    body = _health(tmp_path, monkeypatch, None, 'abc1234')
    assert body['ui'] is None


@pytest.mark.parametrize(('stamp_sha', 'head'), [
    ('unknown', 'abc1234'),  # git was unavailable at build time
    ('abc1234', ''),  # the server cannot read its own checkout
])
def test_an_unknown_sha_is_not_called_stale(tmp_path, monkeypatch, stamp_sha, head):
    body = _health(tmp_path, monkeypatch, {**STAMP, 'sha': stamp_sha}, head)
    assert body['ui']['stale'] is None


# --- which commits make a bundle stale (issue 307) --------------------------


def _commit(repo, path, text):
    import subprocess

    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')
    run = ['git', '-c', 'user.name=t', '-c', 'user.email=t@t']
    subprocess.run([*run, 'add', '-A'], cwd=repo, check=True)
    subprocess.run([*run, 'commit', '-qm', path], cwd=repo, check=True)
    return subprocess.run(['git', 'rev-parse', '--short', 'HEAD'], cwd=repo,
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    import subprocess

    repo = tmp_path / 'checkout'
    repo.mkdir()
    subprocess.run(['git', 'init', '-q'], cwd=repo, check=True)
    monkeypatch.setattr(server, '_CHECKOUT', repo)
    return repo


def test_a_commit_that_leaves_the_ui_alone_does_not_make_the_bundle_stale(checkout):
    built = _commit(checkout, 'frontend/src/App.tsx', 'one')
    head = _commit(checkout, 'src/codingdude/engine.py', 'python only')
    assert server._bundle_predates(built, head) is False


def test_a_commit_to_the_ui_after_the_build_makes_the_bundle_stale(checkout):
    built = _commit(checkout, 'frontend/src/App.tsx', 'one')
    _commit(checkout, 'frontend/src/App.tsx', 'two')
    head = _commit(checkout, 'src/codingdude/engine.py', 'python only')
    assert server._bundle_predates(built, head) is True


def test_a_bundle_from_a_commit_this_checkout_lacks_is_unknown(checkout):
    head = _commit(checkout, 'frontend/src/App.tsx', 'one')
    assert server._bundle_predates('fffffff', head) is None


def test_the_server_and_the_build_agree_on_what_feeds_the_bundle():
    import re
    from pathlib import Path

    text = (Path(__file__).parents[1] / 'frontend' / 'buildStamp.js').read_text(
        encoding='utf-8')
    listed = text.split('BUNDLE_INPUT_PATHS = Object.freeze([')[1].split('])')[0]
    assert tuple(re.findall(r"'([^']+)'", listed)) == server._BUNDLE_INPUT_PATHS
