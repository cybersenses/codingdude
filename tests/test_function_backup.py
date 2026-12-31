"""Every function's model has the configured backup, and a takeover is said."""
from dataclasses import replace

import pytest
from helpers import say, scripted
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelAPIError

from codingdude import engine as engine_mod


def dead(messages, info):
    raise ModelAPIError(model_name='dead', message='connection refused')


def configured(engine, **models):
    engine._config = replace(engine._config, models=replace(engine._config.models, **models))
    return engine


@pytest.fixture
def named(monkeypatch):
    """Model names resolve to scripted models; `broken` never answers."""
    def build(name, base_url, providers=None):
        if name == 'nokey':
            raise RuntimeError('no credentials')
        return scripted(dead if name == 'broken' else say(f'from {name}'), model_name=name)

    monkeypatch.setattr(engine_mod, '_model_from_name', build)


async def test_a_dead_helper_is_answered_by_the_backup_and_it_is_said(engine, named):
    configured(engine, main='main', subagent='broken', fallback='spare')
    events = []
    engine._failover_sink = events.append
    model = engine._build_subagent_model()
    result = await Agent(model).run('hi')
    assert result.output == 'from spare'
    assert model.model_name == 'broken', 'it is still the function\'s own model'
    assert [(e['type'], e['model'], e['backup']) for e in events] == [
        ('MODEL_FAILOVER', 'broken', 'spare')]


def test_no_backup_means_none_for_any_function(engine, named):
    configured(engine, main='main', subagent='broken', fallback='main')
    assert not hasattr(engine._build_subagent_model(), 'models')
    assert not hasattr(engine.build_model(main='other'), 'models')


@pytest.mark.parametrize('backup', ['helper', 'nokey'])
def test_a_backup_that_cannot_help_is_left_out(engine, named, backup):
    configured(engine, main='main', subagent='helper', fallback=backup)
    assert not hasattr(engine._build_subagent_model(), 'models')


async def test_specialists_and_the_evaluator_have_it_too(engine, named, workdir, monkeypatch):
    from codingdude.config import FunctionModelConfig

    configured(engine, main='main', subagent='main', fallback='spare', functions={
        'evaluator': FunctionModelConfig(model='broken'), 'reviewer': FunctionModelConfig(model='broken')})
    seen = {}
    from codingdude import evaluator, plugins

    class Grader(evaluator.WorkEvaluator):
        def __init__(self, **kw):
            seen['evaluator'] = kw['model']
            super().__init__(**kw)

    monkeypatch.setattr(evaluator, 'WorkEvaluator', Grader)
    build = plugins.build_delegation_toolset

    def toolset(*args, **kw):
        seen['specialist'] = kw['model_resolver']('broken')
        return build(*args, **kw)

    monkeypatch.setattr(plugins, 'build_delegation_toolset', toolset)
    await engine.run(prompt='hi', workdir=workdir)
    seen['review'] = engine._build_review_model()
    for name in ('evaluator', 'specialist', 'review'):
        assert (await Agent(seen[name]).run('hi')).output == 'from spare', name


async def test_a_review_by_the_backup_says_so(engine, named, monkeypatch):
    configured(engine, main='main', subagent='broken', fallback='spare')

    async def findings(db, sid, home, model, **kw):
        return (await Agent(model).run('hi')).output

    monkeypatch.setattr('codingdude.planning.review_diff_findings', findings)
    text = await engine.review('s')
    assert text.startswith('from spare')
    assert 'spare' in text.splitlines()[-1] and 'broken' in text.splitlines()[-1]


def test_a_failure_of_both_models_names_the_causes():
    """Not "All models from FallbackModel failed (2 sub-exceptions)"."""
    from pydantic_ai.exceptions import FallbackExceptionGroup

    from codingdude.errors import failure_text

    group = FallbackExceptionGroup('All models from FallbackModel failed', [
        ConnectionError('server is gone'), ConnectionError('server is gone'),
        ValueError('no credit')])
    assert failure_text(group) == 'ConnectionError: server is gone; ValueError: no credit'
    assert failure_text(ValueError('x')) == 'ValueError: x'
