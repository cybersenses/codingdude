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
"""Failover: a dead primary model transparently falls back."""

from helpers import say, scripted
from pydantic_ai.exceptions import ModelAPIError


def dead(messages, info):
    raise ModelAPIError(model_name='dead-primary', message='unavailable')


async def test_dead_primary_falls_back(engine, workdir):
    outcome = await engine.run(
        prompt='hi',
        workdir=workdir,
        model=engine.build_model(
            main=scripted(dead), fallback=scripted(say('from fallback'))
        ),
    )
    assert outcome.output == 'from fallback'


async def test_healthy_primary_never_touches_fallback(engine, workdir):
    def must_not_run(messages, info):
        raise AssertionError('fallback model must not be called when primary is healthy')

    outcome = await engine.run(
        prompt='hi',
        workdir=workdir,
        model=engine.build_model(
            main=scripted(say('from primary')), fallback=scripted(must_not_run)
        ),
    )
    assert outcome.output == 'from primary'


async def test_fallback_without_credentials_is_dropped(engine, workdir, monkeypatch):
    """No ZAI key configured → the run still works, just without the safety net."""
    monkeypatch.delenv('ZAI_API_KEY', raising=False)

    outcome = await engine.run(
        prompt='hi', workdir=workdir, model=engine.build_model(main=scripted(say('solo')))
    )
    assert outcome.output == 'solo'


async def test_fallback_base_url_builds_fallback_model(engine, workdir, monkeypatch):
    """A custom fallback endpoint (e.g. GLM coding plan) is honored."""
    from codingdude.config import Config, ModelLineup, ShellConfig
    from codingdude.engine import Engine

    monkeypatch.setenv('ZAI_API_KEY', 'dummy-key')
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'dummy-key')
    config = Config(
        models=ModelLineup(
            main='deepseek:deepseek-v4-pro',
            subagent='deepseek:deepseek-v4-flash',
            fallback='zai:glm-5.3',
            fallback_base_url='https://api.z.ai/api/coding/paas/v4',
        ),
        shell=ShellConfig(),
    )
    fallback_engine = Engine(config=config, db=engine._db)
    model = fallback_engine.build_model()
    assert type(model).__name__ == 'FallbackModel'
    fallback = model.models[-1]
    assert 'coding/paas/v4' in str(fallback.client.base_url)


# --- R106 #462: the failover must reach the path the app actually uses -------
# Both frontends resolve the model themselves (`worker._resolve_model`) and
# hand the engine a Model instance. Every test above passes an *already
# wrapped* model in, so the suite stayed green while the real path ran on a
# bare model and the configured fallback never saw a request.


async def test_bare_model_still_fails_over(engine, workdir, monkeypatch):
    """The production shape: a resolved Model, failover added by the engine."""
    real_build = engine.build_model
    monkeypatch.setattr(
        engine, 'build_model',
        lambda main=None, **kwargs: real_build(
            main=main, fallback=scripted(say('from fallback')),
        ),
    )

    outcome = await engine.run(prompt='hi', workdir=workdir, model=scripted(dead))

    assert outcome.output == 'from fallback'


def test_caller_supplied_model_is_wrapped_with_the_failover(engine, monkeypatch):
    from pydantic_ai.models.fallback import FallbackModel

    primary = scripted(say('p'))
    monkeypatch.setattr(
        engine, 'build_model',
        lambda main=None, **kwargs: FallbackModel(main, scripted(say('f'))),
    )

    resolved = engine._resolve_run_model(primary, None, None)

    assert isinstance(resolved, FallbackModel)
    assert resolved.models[0] is primary


def test_already_wrapped_model_is_not_wrapped_again(engine, monkeypatch):
    from pydantic_ai.models.fallback import FallbackModel

    wrapped = FallbackModel(scripted(say('p')), scripted(say('f')))

    def must_not_rebuild(**kwargs):
        raise AssertionError('an already-wrapped model must pass through untouched')

    monkeypatch.setattr(engine, 'build_model', must_not_rebuild)

    assert engine._resolve_run_model(wrapped, None, None) is wrapped


def test_vision_override_is_not_wrapped(engine, monkeypatch):
    """The text fallback is not known image-capable (R106 #462)."""
    from pathlib import Path

    vision = scripted(say('v'))
    monkeypatch.setattr(
        engine, 'build_model',
        lambda main=None, **kwargs: object(),
    )

    resolved = engine._resolve_run_model(
        scripted(say('m')), Path('shot.png'), vision,
    )

    assert resolved is vision


def test_window_is_taken_from_the_model_that_answers_first():
    """R106 #462: a wrapper's composite name matches no window entry."""
    from pydantic_ai.models.fallback import FallbackModel

    from codingdude.run_pipeline import operator_model_name

    primary = scripted(say('p'))
    wrapped = FallbackModel(primary, scripted(say('f')))

    assert operator_model_name(wrapped) == primary.model_name
    assert operator_model_name(primary) == primary.model_name

