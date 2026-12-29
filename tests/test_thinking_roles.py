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
"""R114: thinking is a per-role setting, and `off` means nothing is reserved.

The two halves of the change are pinned here because they were the two bugs:
a global level decided for every role at once, and an `off` level still raised
the answer floor as if the run were thinking.
"""
from dataclasses import replace

import pytest

from codingdude.capabilities import thinking_setting, will_think
from codingdude.functions import FUNCTIONS, resolve_function_config

GEMMA = 'hf:unsloth/gemma-4-12B-it-qat-GGUF/gemma-4-12B-it-qat-UD-Q4_K_XL.gguf'


def _gemma():
    from codingdude.config import ProviderDef
    from codingdude.engine import _model_from_name

    return _model_from_name(f'magnitude:{GEMMA}', None, {
        'magnitude': ProviderDef(base_url='http://127.0.0.1:10100/inference/v1'),
    })


# ---- the role registry carries the session's own role ----


def test_main_is_a_registry_role_with_the_session_capabilities():
    from codingdude.functions import function_spec

    spec = function_spec('main')
    assert spec is not None
    assert {'shell', 'edit', 'delegation'} <= set(spec.tool_policy)
    # the six delegated specialists keep the read-only contract
    for name, s in FUNCTIONS.items():
        if name == 'main':
            continue
        assert 'shell' not in s.tool_policy, name


def test_thinking_resolves_only_from_the_role_entry():
    """No global fallback: an unset role thinks at the provider default."""
    cfg = replace(
        _defaults(),
        models=replace(
            _defaults().models,
            functions={'main': _role(thinking='medium')},
        ),
    )
    assert resolve_function_config(cfg, 'main') == (
        cfg.models.subagent, 'medium')
    _, thinking = resolve_function_config(cfg, 'coder')
    assert thinking is None


def _defaults():
    from codingdude.config import Config

    return Config.defaults()


def _role(model=None, thinking=None):
    from codingdude.config import FunctionModelConfig

    return FunctionModelConfig(model=model, thinking=thinking)


# ---- `off` is sent, and only a model that thinks reserves room for it ----


@pytest.mark.parametrize('raw', ['off', 'none', 'false', 'disabled'])
def test_off_is_sent_and_reserves_no_thinking_room(raw):
    """Dropping `off` left gemma on its own default, which is to think."""
    model = _gemma()
    assert thinking_setting(model, raw) is False
    assert will_think(model, thinking_setting(model, raw)) is False


@pytest.mark.parametrize('raw', [None, ''])
def test_an_unset_level_leaves_the_model_on_its_own_default(raw):
    model = _gemma()
    assert thinking_setting(model, raw) is None
    assert will_think(model, None) is True


@pytest.mark.parametrize('raw', ['minimal', 'low', 'medium', 'high', 'xhigh'])
def test_a_real_level_reaches_the_model(raw):
    model = _gemma()
    assert thinking_setting(model, raw) == raw
    assert will_think(model, raw) is True
