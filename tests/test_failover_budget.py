# CodingDude - a personal coding agent.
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
"""#467: mid-run failover — the guard must fit the model that ANSWERS.

#463 sized the run's ContextManager from the primary alone (`operator_model_name`
deliberately unwraps the wrapper: the request has to fit the model that
answers first). The moment `FallbackModel` switches to a smaller model, that
budget is the wrong one — the guard blesses a history the fallback rejects.
"""

from __future__ import annotations

from dataclasses import replace

from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.fallback import FallbackModel
from pydantic_ai.models.function import FunctionModel

from codingdude.config import load_config
from codingdude.db import Database
from codingdude.run_pipeline import (
    HistoryManager,
    RunServices,
    context_manager_for,
    failover_names,
)


def _model(name: str) -> FunctionModel:
    """A scripted model that can stream — the run reads deltas by default."""

    def respond(messages, info):
        return ModelResponse(parts=[TextPart(content='ok')])

    async def stream(messages, info):
        yield 'ok'

    return FunctionModel(respond, stream_function=stream, model_name=name)


def _services(home, **overrides) -> RunServices:
    home.mkdir(parents=True, exist_ok=True)
    config = load_config()
    config = replace(config, models=replace(config.models, **overrides))
    return RunServices(
        config=config, db=Database.connect(home), config_home=home,
        extraction_model=lambda: None,
    )


def test_no_chain_keeps_the_primary_window(home):
    """Byte-compatible with the single-model case: the common one."""
    services = _services(home, context_limits={'local:big': 131_072})
    cm = context_manager_for(services, 'big')
    assert cm.model_limit == 131_072
    assert cm.windows == (('big', 131_072),)


def test_a_smaller_fallback_sizes_the_budget(home):
    """The whole point: the smallest window in the chain is the one that fits."""
    services = _services(home, context_limits={
        'local:big': 131_072, 'local:small': 8_192,
    })
    cm = context_manager_for(services, 'big', chain=['small'])
    assert cm.model_limit == 8_192
    assert cm.windows == (('big', 131_072), ('small', 8_192))


def test_a_larger_fallback_does_not_enlarge_the_budget(home):
    """Conservative both ways: a bigger fallback buys no headroom on the primary."""
    services = _services(home, context_limits={
        'local:small': 8_192, 'local:big': 131_072,
    })
    cm = context_manager_for(services, 'small', chain=['big'])
    assert cm.model_limit == 8_192


def test_a_fallback_on_the_same_model_is_not_a_chain(home):
    """Live: `windows: [['deepseek-flash', 128000], ['deepseek-flash', 128000]]`
    in CONTEXT_MAX_TOKENS — a chain that changes nothing, reported as a chain.
    The same name resolves to the same window, so one entry is the fact."""
    services = _services(home, context_limits={'deepseek:deepseek-flash': 128_000})
    cm = context_manager_for(
        services, 'deepseek-flash', chain=['deepseek-flash'],
    )
    assert cm.model_limit == 128_000
    assert cm.windows == (('deepseek-flash', 128_000),)


def test_failover_names_reads_the_wrapper(home):
    wrapper = FallbackModel(_model('primary'), _model('backup'))
    assert failover_names(wrapper) == ['backup']


def test_failover_names_is_empty_without_a_wrapper():
    assert failover_names(_model('solo')) == []


def test_the_history_manager_passes_the_chain_through(home):
    """One resolution path: Engine → HistoryManager → context_manager_for."""
    services = _services(home, context_limits={
        'local:big': 131_072, 'local:small': 8_192,
    })
    manager = HistoryManager(services)
    assert manager.context_manager('big', ['small']).model_limit == 8_192


async def test_a_real_run_budgets_the_smallest_window_and_says_so(home):
    """End to end: the number the run compacted against is in the trace.

    #467's acceptance: `CONTEXT_RESERVED` must name the chain, so an operator
    reading a trace can see WHY the budget is smaller than the primary's
    window — otherwise the smaller number looks like a bug in the lookup.
    """

    from codingdude.db import Database
    from codingdude.engine import Engine

    home.mkdir(parents=True, exist_ok=True)
    workdir = home / 'proj'
    workdir.mkdir()
    config = load_config(home)
    config = replace(config, models=replace(config.models, context_limits={
        'primary-model': 100_000, 'backup-model': 50_000,
    }))
    engine = Engine(config=config, db=Database.connect(home))
    events: list[dict] = []
    fallback = FallbackModel(
        _model('primary-model'), _model('backup-model'),
    )
    await engine.run(
        prompt='hi', workdir=workdir, model=fallback, emit=events.append,
    )
    reserved = next(
        e for e in events if e.get('type') == 'CONTEXT_RESERVED'
    )
    assert reserved['window'] == 50_000
    assert reserved['failover_windows'] == [
        ['primary-model', 100_000], ['backup-model', 50_000],
    ]
