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
"""#463: per-model context windows — the operator map and the endpoint probe.

The bug these pin: `models.context_limit` is keyed by ROLE (whatever `main`
resolves to), so repointing `main` at a server with a different window
inherited the number written for the previous model. A window now comes from
the model it describes — the operator's map first, the connection second.
"""
import json
from dataclasses import replace
from pathlib import Path

import pytest

from codingdude.config import ModelLineup, parse_context_limits
from codingdude.context import (
    DEFAULT_MODEL_LIMIT,
    completion_limit_for,
    explicit_model_limit,
    model_limit_for,
    prime_context_lengths,
    probe_completion_limit,
    probe_context_length,
    reset_probe_cache,
)


class FakeProvider:
    api_key = env_var = None

    def __init__(self, base_url=None):
        self.base_url = base_url


@pytest.fixture(autouse=True)
def _clean_probe_cache():
    reset_probe_cache()
    yield
    reset_probe_cache()


def _transport(routes: dict):
    """A fake HTTP GET: url -> (status, body). Anything else 404s."""
    def send(url, headers, body):
        for suffix, response in routes.items():
            if url.endswith(suffix):
                return response
        return 404, ''
    return send


STRATA_MODELS = (
    200,
    json.dumps({'data': [{
        'id': 'inkling-2-mini-sq-10',
        'context_length': 131_072,
        'max_model_len': 131_072,
        'meta': {'n_ctx': 131_072},
    }]}),
)


# --- the operator map -------------------------------------------------------


def test_explicit_map_wins_over_the_legacy_override():
    limits = {'local:inkling-2-mini-sq-10': 131_072}
    assert model_limit_for('local:inkling-2-mini-sq-10', 40_960, limits) == 131_072


def test_the_longest_matching_key_wins():
    limits = {'inkling': 32_768, 'inkling-2-mini-sq-10': 131_072}
    assert explicit_model_limit('local:inkling-2-mini-sq-10', limits) == 131_072
    assert explicit_model_limit('local:inkling-other', limits) == 32_768


def test_the_map_is_case_insensitive_for_substring_keys():
    limits = {'INKLING': 65_536}
    assert explicit_model_limit('local:inkling-2-mini-sq-10', limits) == 65_536


def test_an_unmatched_map_entry_is_not_a_window():
    assert explicit_model_limit('deepseek:deepseek-flash', {'inkling': 1}) is None
    assert explicit_model_limit('deepseek:deepseek-flash', None) is None


def test_unknown_model_falls_back_to_the_table_then_the_default():
    assert model_limit_for('deepseek:deepseek-flash') == 1_000_000
    assert model_limit_for('nobody:something-unknown') == DEFAULT_MODEL_LIMIT


def test_the_legacy_override_still_answers_when_nothing_is_measured():
    # Today's behaviour for a config nobody has touched: main is the local
    # qwen3-8b on a dead port, so nothing measures it and the override holds.
    assert model_limit_for('local:qwen3-8b', 40_960) == 40_960


# --- the connection ---------------------------------------------------------


def test_probe_reads_the_advertised_window():
    transport = _transport({'/v1/models': STRATA_MODELS})
    assert probe_context_length(
        'http://127.0.0.1:8080/v1', 'inkling-2-mini-sq-10', transport=transport,
    ) == 131_072


def test_probe_reads_vllm_max_model_len():
    transport = _transport({
        '/v1/models': (200, json.dumps(
            {'data': [{'id': 'm', 'max_model_len': 32_768}]})),
    })
    assert probe_context_length('http://127.0.0.1:1/v1', 'm', transport=transport) == 32_768


def test_probe_falls_back_to_llama_cpp_props():
    # llama.cpp lists no window on /v1/models; /props carries n_ctx.
    transport = _transport({
        '/v1/models': (200, json.dumps({'data': [{'id': 'qwen3-8b'}]})),
        '/props': (200, json.dumps(
            {'default_generation_settings': {'n_ctx': 24_576}})),
    })
    assert probe_context_length(
        'http://127.0.0.1:9931/v1', 'qwen3-8b', transport=transport,
    ) == 24_576


@pytest.mark.parametrize('routes', [
    {},                                                        # nothing answers
    {'/v1/models': (500, 'boom')},                             # server error
    {'/v1/models': (200, 'not json')},                         # garbage
    {'/v1/models': (200, json.dumps({'data': [{'id': 'm'}]}))},  # no window
])
def test_probe_is_fail_open(routes):
    assert probe_context_length(
        'http://127.0.0.1:1/v1', 'm', transport=_transport(routes)
    ) is None


def test_probe_survives_a_transport_that_raises():
    def boom(url, headers, body):
        raise OSError('connection refused')

    assert probe_context_length('http://127.0.0.1:1/v1', 'm', transport=boom) is None


def test_prime_measures_each_configured_slot_once(monkeypatch):
    # An earlier test may have left a configured key in the environment.
    monkeypatch.delenv('DEEPSEEK_API_KEY', raising=False)
    lineup = ModelLineup(
        main='local:inkling-2-mini-sq-10',
        subagent='deepseek:deepseek-flash',
        fallback='deepseek:deepseek-flash',
        vision='local:inkling-2-mini-sq-10',
    )
    providers = {
        'local': FakeProvider('http://127.0.0.1:8080/v1'),
        'deepseek': FakeProvider('https://api.deepseek.com/v1'),
    }
    calls = []

    def send(url, headers, body):
        calls.append(url)
        return STRATA_MODELS

    measured = prime_context_lengths(lineup, providers, transport=send)
    assert measured == {'local:inkling-2-mini-sq-10': 131_072}
    # DeepSeek has no key here, so it cannot be asked. The vision slot reuses
    # the main slot's provider:model, so it is measured once.
    assert calls == ['http://127.0.0.1:8080/v1/models']


# --- the completion cap (R111) ---------------------------------------------


def test_the_boot_probe_also_measures_the_completion_cap(monkeypatch):
    """R111: the answer floor a thinking model needs is its own advertised
    completion allowance. Measured: `max_completion_tokens` 32,768 on the
    endpoint of the model that spent 25,100 tokens thinking and answered
    nothing.

    Both facts come from ONE read of `/models`: the boot probe runs per slot,
    so a second request for a fact the first answer already carried is waste.
    """
    # An earlier test may have left a configured key in the environment.
    monkeypatch.delenv('DEEPSEEK_API_KEY', raising=False)
    lineup = ModelLineup(
        main='magnitude:hf:unsloth/gemma-4-12B-it-qat-GGUF',
        subagent='deepseek:deepseek-flash',
        fallback='deepseek:deepseek-flash',
    )
    providers = {'magnitude': FakeProvider('http://127.0.0.1:10100/inference/v1')}
    calls = []

    def send(url, headers, body):
        calls.append(url)
        # The measured entry shape: the cap is one level down, beside a
        # top-level `context_length` (magnitude, 127.0.0.1:10100).
        return 200, json.dumps({'data': [{
            'id': 'hf:unsloth/gemma-4-12B-it-qat-GGUF',
            'context_length': 262_144,
            'top_provider': {'context_length': 262_144,
                             'max_completion_tokens': 32_768},
        }]})

    prime_context_lengths(lineup, providers, transport=send)

    assert calls == ['http://127.0.0.1:10100/inference/v1/models']
    name = 'magnitude:hf:unsloth/gemma-4-12B-it-qat-GGUF'
    assert model_limit_for(name) == 262_144
    assert completion_limit_for(name) == 32_768
    # And the bare id the run resolves answers from the same measurement.
    assert completion_limit_for('hf:unsloth/gemma-4-12B-it-qat-GGUF') == 32_768


def test_a_silent_endpoint_leaves_the_completion_cap_unmeasured():
    """Discovery must never be the reason a run fails, and an unmeasured cap
    is a normal state (a remote endpoint is never probed at all)."""
    assert probe_completion_limit(
        'http://127.0.0.1:1/v1', 'm',
        transport=_transport({'/models': (500, 'boom')}),
    ) is None
    assert probe_completion_limit(
        'http://127.0.0.1:1/v1', 'm',
        transport=_transport({'/models': (200, json.dumps({'data': []}))}),
    ) is None


def test_a_thinking_run_reserves_the_measured_cap_as_its_answer_floor():
    """The seam the failure happened at: the run's ContextManager.

    `context_manager_for` is what the engine calls with the resolved model, so
    the floor has to be there — the value being computable is not the fix.
    """
    from codingdude.config import load_config
    from codingdude.context import _PROBED_COMPLETIONS, _PROBED_LIMITS
    from codingdude.run_pipeline import RunServices, context_manager_for

    services = RunServices(
        config=load_config(), db=None, config_home=Path('.').resolve(),
        extraction_model=lambda: None,
    )
    name = 'magnitude:hf:unsloth/gemma-4-12B-it-qat-GGUF'
    _PROBED_LIMITS[name] = 262_144
    _PROBED_COMPLETIONS[name] = 32_768

    thinking = context_manager_for(services, name, thinking_on=True)
    assert thinking.completion_floor == 32_768
    # A level the model never sees buys no thinking time, so the floor stays
    # the flat constant and the history keeps the room.
    quiet = context_manager_for(services, name, thinking_on=False)
    assert quiet.answer_floor is None
    assert quiet.completion_floor == 1_024


def test_the_thinking_floor_is_paired_with_its_own_window():
    """R112 follow-up: the live refusal of 2026-12-25, in one test.

    gemma, the primary: 262,144 window, 32,768 advertised completion cap.
    deepseek-flash, the fallback: 128,000 window, a remote endpoint and so
    never probed -> its own 8,192 default. Charging the primary's 32,768
    against the fallback's 128,000 window left history 76,614 with room
    31,809 and refused the run: gemma had 165,953 of room, deepseek-flash
    31,809 against 8,192. Neither member was short; the floor was simply
    another model's number.
    """
    from codingdude.config import load_config
    from codingdude.context import (
        _PROBED_COMPLETIONS,
        _PROBED_LIMITS,
        THINKING_ANSWER_FLOOR_TOKENS,
        chain_answer_floor,
        thinking_answer_floor,
    )
    from codingdude.run_pipeline import RunServices, context_manager_for

    services = RunServices(
        config=load_config(), db=None, config_home=Path('.').resolve(),
        extraction_model=lambda: None,
    )
    name = 'magnitude:hf:unsloth/gemma-4-12B-it-qat-GGUF'
    _PROBED_LIMITS[name] = 262_144
    _PROBED_COMPLETIONS[name] = 32_768
    _PROBED_LIMITS['deepseek:deepseek-flash'] = 128_000
    cm = context_manager_for(
        services, name, chain=('deepseek-flash',), thinking_on=True,
    )
    assert cm.model_limit == 128_000
    assert cm.completion_floor == THINKING_ANSWER_FLOOR_TOKENS
    cm.token_scale = 1.0  # the pairing is under test, not the estimate
    cm.reserve(19_577)
    assert cm.history_target >= 76_614  # the history that was refused fits
    # Both members advertising the same cap: the floor is that cap, as before.
    _PROBED_COMPLETIONS['local:big'] = 32_768
    _PROBED_COMPLETIONS['cloud:small'] = 32_768
    assert chain_answer_floor(
        (('local:big', 262_144), ('cloud:small', 128_000)),
    ) == 32_768
    # One member: chain_answer_floor is exactly thinking_answer_floor.
    assert chain_answer_floor((('a', 128_000),)) == thinking_answer_floor('a')


def test_a_measured_window_beats_the_legacy_override():
    """The defect in one test: repointing main must not inherit 40960."""
    lineup = ModelLineup(
        main='local:inkling-2-mini-sq-10',
        subagent='deepseek:deepseek-flash',
        fallback='deepseek:deepseek-flash',
    )
    providers = {'local': FakeProvider('http://127.0.0.1:8080/v1')}
    prime_context_lengths(
        lineup, providers, transport=_transport({'/v1/models': STRATA_MODELS}),
    )
    assert model_limit_for('local:inkling-2-mini-sq-10', 40_960) == 131_072


def test_the_run_seam_passes_a_bare_name_and_still_resolves_the_window(home):
    """The shape the app actually calls with — the first cut failed here.

    `context_manager_for` is handed the resolved model's `model_name`, which
    is bare (`inkling-2-mini-sq-10`), while config and the probe cache speak
    `provider:model`. Comparing the full key against the bare name made both
    the map and the probe inert at the one seam that matters, leaving the
    stale 40,960 override in charge of a 131,072 server.
    """
    from codingdude.config import load_config
    from codingdude.run_pipeline import RunServices, context_manager_for

    home.mkdir(parents=True)
    (home / 'config.toml').write_text(
        '[models]\n'
        'main = "local:inkling-2-mini-sq-10"\n'
        'subagent = "deepseek:deepseek-flash"\n'
        'fallback = "deepseek:deepseek-flash"\n'
        'context_limit = 40960\n'
        'context_limits = { "local:inkling-2-mini-sq-10" = 98304 }\n'
        '\n[providers.local]\n'
        'base_url = "http://127.0.0.1:8080/v1"\n',
        encoding='utf-8',
    )
    config = load_config(home)
    services = RunServices(
        config=config, db=None, config_home=home,
        extraction_model=lambda: None,
    )

    # No map entry: the probe answers, not the stale override.
    bare_config = replace(config, models=replace(config.models, context_limits=None))
    bare_services = RunServices(
        config=bare_config, db=None, config_home=home,
        extraction_model=lambda: None,
    )
    prime_context_lengths(
        config.models, config.providers,
        transport=_transport({'/v1/models': STRATA_MODELS}),
    )
    assert context_manager_for(
        bare_services, 'inkling-2-mini-sq-10').model_limit == 131_072
    # The operator's map wins over both, on the same bare name.
    assert context_manager_for(
        services, 'inkling-2-mini-sq-10').model_limit == 98_304


def test_a_bare_key_matches_a_prefixed_name_and_vice_versa():
    assert explicit_model_limit('local:qwen3-8b', {'qwen3-8b': 24_576}) == 24_576
    assert explicit_model_limit('qwen3-8b', {'local:qwen3-8b': 24_576}) == 24_576
    assert explicit_model_limit(
        'fallback:qwen3-8b,deepseek-flash', {'qwen3-8b': 24_576},
    ) == 24_576


#: The magnitude framework's model id carries its own colon (`hf:unsloth/...`).
GEMMA_ID = 'hf:unsloth/gemma-4-12B-it-qat-GGUF/gemma-4-12B-it-qat-UD-Q4_K_XL.gguf'
MAGNITUDE_MODELS = (
    200,
    json.dumps({'data': [{
        'id': GEMMA_ID,
        'context_length': 262_144,
        'top_provider': {'max_completion_tokens': 32_768},
    }]}),
)


def test_a_colon_bearing_model_id_still_resolves_its_probed_window():
    """A model id carrying its own colon is not made unfindable by the
    provider-prefix strip: `bare_model_name('hf:unsloth/x')` is `unsloth/x`,
    which matched no key, so the probed window was inert and the model fell
    back to DEFAULT_MODEL_LIMIT (measured on gemma 4 12B via magnitude:
    probed 262144, lookup answered 128000).
    """
    lineup = ModelLineup(
        main='magnitude:' + GEMMA_ID,
        subagent='deepseek:deepseek-flash',
        fallback='deepseek:deepseek-flash',
    )
    measured = prime_context_lengths(
        lineup,
        {'magnitude': FakeProvider('http://127.0.0.1:10100/inference/v1')},
        transport=_transport({'/models': MAGNITUDE_MODELS}),
    )
    assert measured == {'magnitude:' + GEMMA_ID: 262_144}
    # The run seam hands `model_limit_for` the resolved BARE model name.
    assert model_limit_for(GEMMA_ID) == 262_144
    # The operator map answers for either shape of the name.
    assert explicit_model_limit(GEMMA_ID, {'magnitude:' + GEMMA_ID: 49_152}) == 49_152
    assert explicit_model_limit('magnitude:' + GEMMA_ID, {'hf:unsloth': 49_152}) == 49_152


def test_override_applies_to_a_colon_bearing_main_model():
    """`models.context_limit` is scoped to the configured main model; that
    scoping compares names, so it must survive a colon inside the model id."""
    from codingdude.run_pipeline import override_applies

    assert override_applies('magnitude:' + GEMMA_ID, GEMMA_ID) is True
    assert override_applies('magnitude:' + GEMMA_ID, 'deepseek-flash') is False


def test_same_model_matches_behind_one_provider_segment_only():
    from codingdude.context import same_model

    assert same_model('magnitude:' + GEMMA_ID, GEMMA_ID) is True
    assert same_model(GEMMA_ID, 'magnitude:' + GEMMA_ID) is True
    assert same_model('local:Qwen3-8B', 'qwen3-8b') is True
    assert same_model(GEMMA_ID, 'gemma-4-12b') is False
    assert same_model('', GEMMA_ID) is False


def test_an_explicit_map_still_beats_a_measured_window():
    """Escape hatch: a server that advertises more than you want to budget."""
    lineup = ModelLineup(
        main='local:inkling-2-mini-sq-10',
        subagent='deepseek:deepseek-flash',
        fallback='deepseek:deepseek-flash',
    )
    prime_context_lengths(
        lineup, {'local': FakeProvider('http://127.0.0.1:8080/v1')},
        transport=_transport({'/v1/models': STRATA_MODELS}),
    )
    assert model_limit_for(
        'local:inkling-2-mini-sq-10', None, {'inkling-2-mini-sq-10': 49_152},
    ) == 49_152


def test_prime_skips_slots_without_a_base_url():
    lineup = ModelLineup(
        main='local:qwen3-8b',
        subagent='deepseek:deepseek-flash',
        fallback='deepseek:deepseek-flash',
    )
    assert prime_context_lengths(lineup, {'local': FakeProvider(None)}) == {}
    assert model_limit_for('local:qwen3-8b', 40_960) == 40_960  # unchanged


# --- config boundary --------------------------------------------------------


def test_parse_context_limits_accepts_and_trims():
    assert parse_context_limits({' local:qwen3-8b ': 24_576}) == {
        'local:qwen3-8b': 24_576,
    }


@pytest.mark.parametrize('raw', [0, -1, True, 'yes', 1.5])
def test_parse_context_limits_rejects_a_non_positive_window(raw):
    # A 0 window collapses the history budget to the 1-token floor and
    # compacts everything to nothing — refuse instead of clamping.
    with pytest.raises(ValueError):
        parse_context_limits({'qwen3-8b': raw})


def test_parse_context_limits_rejects_a_wrong_shape():
    with pytest.raises(ValueError):
        parse_context_limits(['qwen3-8b'])
    with pytest.raises(ValueError):
        parse_context_limits({'': 1024})


def test_parse_context_limits_passes_none_and_empty_through():
    assert parse_context_limits(None) is None
    assert parse_context_limits({}) is None


def test_the_map_survives_a_get_put_round_trip(home):
    """A GET -> PUT must not wipe it — the failure R94-B #346 fixed once.

    `models_payload` feeds the Config panel: a key missing from the payload is
    a key the panel cannot show, and an unchanged save then clears it.
    """
    from codingdude.config import ModelLineupIn, load_config, models_payload

    home.mkdir(parents=True)
    (home / 'config.toml').write_text(
        '[models]\ncontext_limits = { "local:qwen3-8b" = 24576 }\n',
        encoding='utf-8',
    )
    config = load_config(home)
    assert config.models.context_limits == {'local:qwen3-8b': 24_576}

    payload = models_payload(config)['models']
    assert payload['context_limits'] == {'local:qwen3-8b': 24_576}
    # And the save-side boundary accepts exactly what the payload carries.
    assert ModelLineupIn(**{
        k: v for k, v in payload.items() if k in ModelLineupIn.model_fields
    }).context_limits == {'local:qwen3-8b': 24_576}


def test_a_project_models_override_keeps_the_map(home):
    """Dropping it in the project merge reset per-model windows silently."""
    from codingdude.config import apply_project_models, load_config

    home.mkdir(parents=True)
    (home / 'config.toml').write_text(
        '[models]\ncontext_limits = { "local:qwen3-8b" = 24576 }\n',
        encoding='utf-8',
    )
    workdir = home / 'proj'
    workdir.mkdir()
    (workdir / '.codingdude.toml').write_text(
        '[models]\nrequest_limit = 42\n', encoding='utf-8',
    )
    merged = apply_project_models(load_config(home), workdir)
    assert merged.models.request_limit == 42
    assert merged.models.context_limits == {'local:qwen3-8b': 24_576}


def test_defer_mcp_tools_survives_every_config_seam(home):
    """#464: the switch is read, round-tripped through the panel, and survives a
    project override.

    `load_config` reads `[models]` field by field and `models_payload` feeds the
    Config panel, so a key missing from either seam does not error — it silently
    falls back to the default. For this switch that means an operator who turned
    deferral OFF for a model that cannot drive tool search would get deferral
    back, with no signal (the same failure R94-B #346 and #463 each fixed once).
    """
    from codingdude.config import ModelLineupIn, apply_project_models, load_config, models_payload

    home.mkdir(parents=True)
    (home / 'config.toml').write_text(
        '[models]\ndefer_mcp_tools = false\n', encoding='utf-8',
    )
    config = load_config(home)
    assert config.models.defer_mcp_tools is False

    payload = models_payload(config)['models']
    assert payload['defer_mcp_tools'] is False
    saved = ModelLineupIn(**{
        k: v for k, v in payload.items() if k in ModelLineupIn.model_fields
    })
    assert saved.defer_mcp_tools is False

    workdir = home / 'proj'
    workdir.mkdir()
    (workdir / '.codingdude.toml').write_text(
        '[models]\nrequest_limit = 42\n', encoding='utf-8',
    )
    merged = apply_project_models(config, workdir)
    assert merged.models.request_limit == 42
    assert merged.models.defer_mcp_tools is False
