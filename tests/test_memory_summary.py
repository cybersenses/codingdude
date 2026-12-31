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
"""Issue 338: digests a local model writes, out of everybody's way."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from helpers import say, scripted
from pydantic_ai.exceptions import ModelHTTPError

from codingdude import memory_summary
from codingdude.config import ProviderDef, load_config
from codingdude.memory_archive import MemoryArchiveStore, build_archive_toolset
from codingdude.memory_summary import local_model, summarise_while_idle, summary_pass

LONG = 'I looked at the cache first. ' * 40 + 'So the lock in db.py is the cause.'
SUMMARY = '# The lock is the cause\n\nThe lock in `db.py` causes the stall.\nThe cache is fine.'


@pytest.fixture
def archive(db):
    return MemoryArchiveStore(db)


def add(archive, n=1, kind='thinking', original=LONG):
    return archive.add('history', kind, 'I looked', 'I looked ... cause', original,
                       f'history:s#{n}:0', tokens_before=300, tokens_after=100)


async def test_a_summary_replaces_the_digest_and_never_the_original(db, archive):
    entry = add(archive)
    assert await summary_pass(db, scripted(say(SUMMARY))) == 1
    got = archive.open(entry)
    assert got['subject'] == 'The lock is the cause'
    assert got['digest'] == 'The lock in `db.py` causes the stall. The cache is fine.'
    assert got['original'] == LONG and got['digest_by'] == 'scripted'
    assert got['lossy'] and got['compaction_ratio'] < 0.1
    # The search index follows, and the agent is told what it is reading.
    assert [h['id'] for h in archive.search('stall')] == [entry]
    recall = build_archive_toolset(archive).tools['recall'].function
    assert '(summary)' in recall('stall')
    assert await summary_pass(db, scripted(say('never asked again'))) == 0


@pytest.mark.parametrize('answer', ['', 'only a headline', 'head\n' + 'x ' * 451])
async def test_an_answer_that_is_no_summary_leaves_the_plain_digest(db, archive, answer):
    entry = add(archive)
    assert await summary_pass(db, scripted(say(answer))) == 0
    assert archive.open(entry)['digest'] == 'I looked ... cause'
    assert archive.without_summary(('thinking',), 1, 9) == [], 'it is not tried forever'


async def test_a_server_that_is_gone_is_tried_again_later(db, archive):
    add(archive)

    def gone(messages, info):
        raise ModelHTTPError(503, 'm', 'loading')

    assert await summary_pass(db, scripted(gone)) == 0
    assert len(archive.without_summary(('thinking',), 1, 9)) == 1


async def test_only_long_conversation_parts_are_worth_asking_about(db, archive):
    add(archive, 1, original='short enough to keep')
    add(archive, 2, kind='fact')
    assert await summary_pass(db, scripted(say(SUMMARY))) == 0


async def test_a_summary_in_one_paragraph_gets_its_first_sentence_as_headline(db, archive):
    entry = add(archive)
    text = 'The lock is the cause. ' + 'It stalls every writer that waits for it in db.py.'
    assert await summary_pass(db, scripted(say(text))) == 1
    got = archive.open(entry)
    assert got['subject'] == 'The lock is the cause'
    assert got['digest'].startswith('It stalls')


# --- when, and with what -----------------------------------------------------

NOW = datetime(2026, 1, 1, 12, tzinfo=UTC)


@pytest.fixture
def ran(db, workdir):
    session = db.create_session(workdir)

    def run(ago_s, model='qwen', status='completed'):
        db.record_run_start(f'r{ago_s}{status}', session)
        if status != 'running':
            db._conn.execute('UPDATE runs SET status = ?, ended_at = ?', (
                status, (NOW - timedelta(seconds=ago_s)).isoformat()))
        db.record_usage(session, model=model, requests=1, input_tokens=1, output_tokens=1)

    return run


def settings(base_url='http://127.0.0.1:9/v1', main='mine:qwen'):
    config = load_config()
    return replace(
        config, models=replace(config.models, main=main, subagent=main),
        providers={'mine': ProviderDef(base_url=base_url, api_key='x')})


@pytest.mark.parametrize('name', ['qwen', 'hf:maker/qwen.gguf'])
def test_the_local_model_that_just_ran_is_used(db, home, ran, name):
    ran(120, name)
    assert local_model(settings(main=f'mine:{name}'), db, NOW).model_name == name


@pytest.mark.parametrize('ago, used, base_url', [
    (10, 'qwen', 'http://127.0.0.1:9/v1'),       # the user may still be there
    (3600, 'qwen', 'http://127.0.0.1:9/v1'),     # no longer loaded, perhaps
    (120, 'other', 'http://127.0.0.1:9/v1'),     # another model is loaded
    (120, 'qwen', 'https://api.example.com/v1'), # costs money
])
def test_otherwise_nothing_is_asked(db, home, ran, ago, used, base_url):
    ran(ago, used)
    assert local_model(settings(base_url), db, NOW) is None


def test_not_before_any_run_nor_during_one(db, home, ran):
    assert local_model(settings(), db, NOW) is None
    ran(120)
    ran(0, status='running')
    assert local_model(settings(), db, NOW) is None


async def test_a_run_that_starts_stops_it(db, archive, home, ran, monkeypatch):
    add(archive)
    stopped = []

    async def slow(*a):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            stopped.append(True)
            raise

    monkeypatch.setattr(memory_summary, 'summarise', slow)
    monkeypatch.setattr(memory_summary, 'local_model', lambda *a: 'm')
    task = asyncio.create_task(summarise_while_idle(db, settings(), poll_s=0.02))
    await asyncio.sleep(0.05)
    ran(0, status='running')
    assert await asyncio.wait_for(task, 5) == 0 and stopped == [True]
    assert len(archive.without_summary(('thinking',), 1, 9)) == 1
