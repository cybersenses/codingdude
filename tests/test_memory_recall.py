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
"""Agent recall (R107-4): the skill blurb, `recall` and `open_archive`."""

from codingdude.db import Database
from codingdude.memory_archive import MemoryArchiveStore, build_archive_toolset
from codingdude.seed import _seed_dir
from codingdude.skills import SkillRegistry

_ORIGINAL = 'the prefill took 177s at 720 tok/s because the prompt was 127k tokens'


def _tools(archive, workdir=None):
    return {name: t.function
            for name, t in build_archive_toolset(archive, workdir).tools.items()}


def _seed(archive, subject='context budget', digest='ctx budget 24k',
          workdir=None, kind='thinking', original=_ORIGINAL):
    return archive.add(
        'history', kind, subject, digest, original,
        f'history:s1#{subject}:0', session_id='s1', workdir=workdir,
    )


def test_recall_returns_digests_and_never_the_original(db):
    archive = MemoryArchiveStore(db)
    archive_id = _seed(archive)

    out = _tools(archive)['recall']('budget')

    assert f'#{archive_id}' in out
    assert 'ctx budget 24k' in out
    assert _ORIGINAL not in out


def test_recall_says_so_when_nothing_matches(db):
    out = _tools(MemoryArchiveStore(db))['recall']('a subject never archived')
    assert 'no archived memory matches' in out


def test_open_archive_returns_the_original(db):
    archive = MemoryArchiveStore(db)
    archive_id = _seed(archive)

    out = _tools(archive)['open_archive'](archive_id)

    assert _ORIGINAL in out
    assert 'context budget' in out


def test_open_archive_reports_an_unknown_id(db):
    assert 'no archive entry #999' in _tools(MemoryArchiveStore(db))[
        'open_archive'
    ](999)


def test_recall_is_scoped_to_the_workdir(db):
    archive = MemoryArchiveStore(db)
    mine = _seed(archive, subject='mine budget', workdir='C:/proj')
    other = _seed(archive, subject='other budget', workdir='C:/other')

    out = _tools(archive, 'C:/proj')['recall']('budget')

    assert f'#{mine}' in out
    assert f'#{other}' not in out


def test_recall_caps_the_result_set(db):
    archive = MemoryArchiveStore(db)
    for i in range(40):
        archive.add('history', 'thinking', f'budget {i}', f'budget digest {i}',
                    'o', f'history:s1#{i}:0')

    out = _tools(archive)['recall']('budget', limit=500)

    assert out.count('\n- #') == 25          # RECALL_LIMIT_MAX, not 40


# ---- the skill (ADR #205: constant size, never an index) ------------------


def _registry() -> SkillRegistry:
    return SkillRegistry(_seed_dir())


def test_the_recall_skill_is_in_the_seed_and_loads():
    registry = _registry()
    assert 'memory-recall' in {s['name'] for s in registry.index()}
    body = registry.load('memory-recall')
    assert 'recall(' in body and 'open_archive(' in body


def test_the_skill_blurb_does_not_grow_with_the_archive(db):
    """The whole point of a skill over an index: constant prompt cost."""
    registry = _registry()
    before = registry.index()
    body_before = registry.load('memory-recall')
    archive = MemoryArchiveStore(db)
    for i in range(25):
        _seed(archive, subject=f'secret subject {i}', digest=f'digest {i}')

    assert registry.index() == before
    assert registry.load('memory-recall') == body_before
    assert 'secret subject' not in body_before
    assert len(body_before) < 2_000


def test_only_the_skill_description_enters_the_index():
    """The index line is name + description; that is what must stay small."""
    entry = [s for s in _registry().index() if s['name'] == 'memory-recall'][0]
    assert len(entry['description']) < 200


# ---- upstream: the tools reach a real engine toolset ----------------------


async def test_wired_into_build_all(tmp_path, monkeypatch):
    from codingdude.config import Config
    from codingdude.plugins import PluginContext, build_all

    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setattr('codingdude.mcp_config.ensure_default_mcp', lambda *_: None)
    monkeypatch.setattr('codingdude.plugins.merged_mcp_server_names', lambda *_: [])
    db = Database.connect(home)
    ctx = PluginContext(
        workdir=tmp_path, config=Config.defaults(), db=db,
        session_id='s9', home=home,
    )

    toolsets = await build_all(ctx)
    names = {t.name for ts in toolsets for t in getattr(ts, 'tools', {}).values()}

    assert {'recall', 'open_archive'} <= names
