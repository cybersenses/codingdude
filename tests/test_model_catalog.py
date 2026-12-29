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
"""What the Settings screen is told about models, and the servers it can find."""
import json

import pytest

from codingdude import model_catalog
from codingdude.capabilities import ThinkingSupport
from codingdude.config import (
    Config,
    ProviderDef,
    list_provider_models,
    verify_provider_keys,
)
from codingdude.model_catalog import (
    describe_model,
    find_local_servers,
    native_thinking,
    thinking_choices,
)

LOCAL = 'http://127.0.0.1:9999/v1'
#: As the local server returned it on 2026-12-21.
GEMMA = {
    'id': 'hf:unsloth/gemma-4-12B-it-qat-UD-Q4_K_XL.gguf',
    'name': 'Gemma 4 12B (Q4 QAT)', 'description': 'Mid-size dense model.',
    'context_length': 262_144,
    'architecture': {'input_modalities': ['text', 'image']},
    'reasoning': {'supported_efforts': ['none', 'high'],
                  'default_effort': 'high', 'default_enabled': True,
                  'mandatory': False},
    'top_provider': {'max_completion_tokens': 32_768},
}


@pytest.fixture(autouse=True)
def _no_keys(monkeypatch):
    for name in ('LAN_API_KEY', 'DEEPSEEK_API_KEY', 'ZAI_API_KEY', 'GITHUB_PAT'):
        monkeypatch.delenv(name, raising=False)


def _config(**providers) -> Config:
    from dataclasses import replace

    return replace(Config.defaults(), providers=providers)


def _serving(*entries, calls=None):
    def send(url, headers, body):
        if calls is not None:
            calls.append((url, body))
        return 200, json.dumps({'data': list(entries)})
    return send


@pytest.mark.parametrize(('support', 'expected'), [
    (ThinkingSupport(True, frozenset({'none', 'high'})), ['off', 'high']),
    (ThinkingSupport(True, frozenset({'low', 'medium', 'xhigh'})),
     ['low', 'medium', 'xhigh']),
    # An endpoint's `max` is what asking for xhigh reaches.
    (ThinkingSupport(True, frozenset({'low', 'high', 'max'})),
     ['low', 'high', 'xhigh']),
    (ThinkingSupport(True), ['off', 'minimal', 'low', 'medium', 'high', 'xhigh']),
    (ThinkingSupport(True, mandatory=True),
     ['minimal', 'low', 'medium', 'high', 'xhigh']),
    (ThinkingSupport(False), []),
])
def test_only_levels_that_make_a_difference_are_offered(support, expected):
    assert thinking_choices(support) == expected


def test_a_reported_model_is_described_from_its_entry():
    assert describe_model('magnitude', GEMMA) == {
        'name': 'Gemma 4 12B (Q4 QAT)', 'description': 'Mid-size dense model.',
        'context': 262_144, 'max_output': 32_768, 'images': True,
        'thinking': {'choices': ['off', 'high'], 'by_default': True},
    }


def test_what_nobody_reported_is_unknown_not_guessed():
    assert describe_model('lan', {'id': 'mystery'}) == {
        'name': None, 'description': None, 'context': None, 'max_output': None,
        'images': None, 'thinking': None,
    }


def test_the_operators_window_outranks_the_endpoint():
    facts = describe_model(
        'magnitude', GEMMA, limits={f'magnitude:{GEMMA["id"]}': 64_000})
    assert facts['context'] == 64_000


def test_a_native_provider_answers_from_its_profile():
    support = native_thinking('zai', 'glm-5.3')
    assert support is not None and support.mandatory
    assert thinking_choices(support) == ['low', 'high', 'xhigh']
    assert native_thinking('no-such-provider', 'x') is None


def test_a_local_server_without_a_key_lists_its_models():
    listed = list_provider_models(
        _config(lan=ProviderDef(base_url=LOCAL)), transport=_serving(GEMMA))
    assert listed['lan']['configured'] and listed['lan']['ok']
    assert listed['lan']['models'] == [GEMMA['id']]
    assert listed['lan']['details'][GEMMA['id']]['images'] is True


def test_an_online_server_without_a_key_is_never_asked():
    calls: list = []
    listed = list_provider_models(
        _config(lan=ProviderDef(base_url='https://models.example/v1')),
        transport=_serving(GEMMA, calls=calls))
    assert not listed['lan']['configured'] and calls == []


def test_checking_a_keyless_local_server_does_not_start_a_model():
    calls: list = []
    checked = verify_provider_keys(
        _config(lan=ProviderDef(base_url=LOCAL)),
        transport=_serving(GEMMA, calls=calls))
    assert checked['lan']['ok'] is True
    assert calls == [(LOCAL + '/models', None)]


def test_one_connection_can_be_checked_alone():
    calls: list = []
    checked = verify_provider_keys(
        _config(a=ProviderDef(base_url=LOCAL), b=ProviderDef(base_url=LOCAL)),
        transport=_serving(calls=calls), only='b')
    assert list(checked) == ['b'] and len(calls) == 1


def test_local_servers_that_answer_and_are_not_connected_are_found(monkeypatch):
    monkeypatch.setattr(model_catalog, 'LOCAL_SERVERS', (
        ('one', 'One', 'http://127.0.0.1:9001/v1'),
        ('two', 'Two', 'http://127.0.0.1:9002/v1'),
        ('three', 'Three', 'http://localhost:9999/v1'),
    ))
    asked: list = []

    def send(url, headers, body):
        asked.append(url)
        if ':9001' in url:
            raise ConnectionRefusedError
        return 200, json.dumps({'data': [GEMMA]})

    found = find_local_servers(
        _config(lan=ProviderDef(base_url=LOCAL)), transport=send)
    assert found == [{'name': 'two', 'label': 'Two',
                      'base_url': 'http://127.0.0.1:9002/v1', 'models': 1}]
    assert not any(':9999' in url for url in asked)  # already connected


def test_no_backup_means_no_failover():
    from pydantic_ai.models.fallback import FallbackModel

    from codingdude.engine import Engine

    config = _config(lan=ProviderDef(base_url=LOCAL))
    engine = Engine.__new__(Engine)
    engine._config = config
    engine._failover_sink = None
    assert not isinstance(
        engine.build_model(main='lan:a', fallback='lan:a'), FallbackModel)
    assert isinstance(
        engine.build_model(main='lan:a', fallback='lan:b'), FallbackModel)


def _reviewing_with(**evaluator):
    from dataclasses import replace

    from codingdude.config import FunctionModelConfig
    from codingdude.engine import Engine

    config = _config(lan=ProviderDef(base_url=LOCAL))
    config = replace(config, models=replace(
        config.models, main='lan:big', subagent='lan:small',
        functions={'evaluator': FunctionModelConfig(**evaluator)}))
    engine = Engine.__new__(Engine)
    engine._config = config
    engine._extraction_model = 'helpers model'
    return engine, config


def test_reviews_run_on_the_evaluators_own_model():
    engine, _ = _reviewing_with(model='lan:careful')
    assert engine._build_review_model().model_name == 'careful'
    engine, _ = _reviewing_with(thinking='low')
    assert engine._build_review_model() == 'helpers model'


def test_an_evaluator_with_only_a_thinking_level_uses_it():
    from codingdude.evaluator import resolve_evaluator_from_config

    _, config = _reviewing_with(thinking='off')
    model, _ = resolve_evaluator_from_config(config)
    assert model.model_name == 'small'
    _, config = _reviewing_with()
    assert resolve_evaluator_from_config(config) == (None, None)
