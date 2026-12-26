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

from codingdude.config import parse_thinking
from codingdude.context import COMPLETION_FLOOR_TOKENS, chain_answer_floor
from codingdude.functions import FUNCTIONS, resolve_function_config
from codingdude.run_pipeline import thinking_reaches


class _Gemma:
    model_name = ('hf:unsloth/gemma-4-12B-it-qat-GGUF/'
                  'gemma-4-12B-it-qat-UD-Q4_K_XL.gguf')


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


# ---- `off` reserves nothing ----


@pytest.mark.parametrize('raw', ['off', 'none', 'false', 'disabled', None, ''])
def test_a_non_level_thinking_setting_reaches_nothing(raw):
    assert thinking_reaches(_Gemma(), parse_thinking(raw)) is False


@pytest.mark.parametrize('raw', ['minimal', 'low', 'medium', 'high', 'xhigh'])
def test_a_real_level_reaches_the_model(raw):
    assert thinking_reaches(_Gemma(), parse_thinking(raw)) is True


def test_thinking_off_keeps_the_plain_completion_floor():
    """The 7,168-token over-reserve: the floor is only raised when the model
    actually gets a thinking level (R111's `thinking_on` gate)."""
    windows = ((_Gemma.model_name, 262144), ('deepseek-flash', 128000))
    floor_on = chain_answer_floor(windows)
    assert floor_on is not None and floor_on > COMPLETION_FLOOR_TOKENS
    # thinking_reaches is what feeds `thinking_on`; off -> False -> no floor.
    assert thinking_reaches(_Gemma(), parse_thinking('off')) is False
