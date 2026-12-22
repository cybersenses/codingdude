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
