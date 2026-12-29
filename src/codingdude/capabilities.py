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
"""What each model can do about thinking, and the one place that decides it.

Two questions used to be answered separately in five modules, by matching model
names: "may this model be sent a thinking level?" and "will it think?". They
disagreed, and `off` was dropped before the request while the local gemma
thinks unless it is told not to, so `off` meant `on`.

The facts live on the model's profile, where pydantic-ai already reads them:

- a native provider (Z.AI, DeepSeek, OpenAI) ships its own profile;
- an OpenAI-compatible endpoint gets one from what its own `/models` entry
  reports (`ThinkingSupport.from_models_entry`, recorded by the boot probe);
- an endpoint that reports nothing falls back to the short name table in
  `config.local_reasoning_efforts`.

Everything that sends a setting asks `thinking_setting`; everything that budgets
for one asks `will_think`.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: The `reasoning_effort` vocabulary pydantic-ai can order. A server may report
#: a word outside it, which must not reach a profile: the clamp would raise.
_EFFORTS = frozenset(
    {'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'})


@dataclass(frozen=True)
class ThinkingSupport:
    """What one endpoint reports about one model's thinking."""

    supported: bool
    #: Accepted `reasoning_effort` values; None when the endpoint takes the
    #: parameter without listing its values.
    efforts: frozenset[str] | None = None
    by_default: bool = False
    mandatory: bool = False

    @property
    def can_turn_off(self) -> bool:
        return not self.mandatory and (
            self.efforts is None or 'none' in self.efforts)

    def profile(self) -> dict[str, Any]:
        """The pydantic-ai profile fields that carry these facts."""
        if not self.supported:
            return {'supports_thinking': False}
        fields: dict[str, Any] = {
            'supports_thinking': True,
            'thinking_enabled_by_default': self.by_default,
            'thinking_always_enabled': not self.can_turn_off,
        }
        if self.efforts is not None:
            fields['openai_reasoning_efforts'] = self.efforts
            fields['openai_chat_supports_max_reasoning_effort'] = (
                'max' in self.efforts)
        return fields

    @classmethod
    def from_models_entry(cls, entry: dict) -> ThinkingSupport | None:
        """Read one `/models` entry; None when it says nothing about thinking.

        Shapes covered: magnitude and OpenRouter (`reasoning.supported_efforts`
        and `supported_parameters`), DeepSeek (`effort.supported_levels`).
        """
        reasoning = entry.get('reasoning')
        if isinstance(reasoning, dict):
            efforts = _efforts(reasoning.get('supported_efforts'))
            default = reasoning.get('default_effort')
            enabled = reasoning.get('default_enabled')
            mandatory = reasoning.get('mandatory') is True
            return cls(
                supported=True, efforts=efforts, mandatory=mandatory,
                by_default=mandatory or (
                    enabled if isinstance(enabled, bool)
                    else default not in (None, 'none')),
            )
        effort = entry.get('effort')
        if isinstance(effort, dict):
            default = effort.get('default_level')
            return cls(
                supported=True, efforts=_efforts(effort.get('supported_levels')),
                by_default=default not in (None, 'none'),
            )
        parameters = entry.get('supported_parameters')
        if isinstance(parameters, list) and parameters:
            return cls(supported='reasoning_effort' in parameters)
        return None


def _efforts(value: object) -> frozenset[str] | None:
    if not isinstance(value, list):
        return None
    known = frozenset(v for v in value if isinstance(v, str)) & _EFFORTS
    return known or None


#: Reported support by `provider:model`, filled by the boot probe
#: (`context.prime_context_lengths`) alongside the measured windows.
_PROBED_THINKING: dict[str, ThinkingSupport] = {}


def record_thinking(name: str, support: ThinkingSupport) -> None:
    _PROBED_THINKING[name] = support


def reset_thinking() -> None:
    _PROBED_THINKING.clear()


def thinking_support_for(name: str) -> ThinkingSupport | None:
    """The endpoint's own report for `name`, else the name table, else None."""
    from .config import local_reasoning_efforts
    from .context import same_model

    for key, support in _PROBED_THINKING.items():
        if same_model(key, name):
            return support
    efforts = local_reasoning_efforts(name)
    if efforts is None:
        return None
    # Every model in the table thinks unless it is told not to.
    return ThinkingSupport(supported=True, efforts=efforts, by_default=True)


def _members(model: Any) -> list[Any]:
    """The model itself, or every member of a failover chain."""
    return list(getattr(model, 'models', None) or ()) or [model]


def _profile(model: Any) -> dict[str, Any]:
    return dict(getattr(model, 'profile', None) or {})


def supports_thinking(model: Any) -> bool:
    """Whether the model, or any failover member, takes a thinking setting.

    One member is enough: pydantic-ai resolves the setting per member against
    that member's own profile, and drops it for one that takes none.
    """
    return any(
        _profile(m).get('supports_thinking', False)
        or _profile(m).get('thinking_always_enabled', False)
        for m in _members(model)
    )


def thinking_setting(model: Any, configured: Any) -> Any:
    """The `thinking` value to send `model`, or None to send nothing.

    `configured` is a config string or an already parsed setting. `off` parses
    to False and IS sent: a model that thinks by default keeps thinking when
    the setting is merely absent. The level itself is not clamped here, because
    each member's profile does that with its own accepted efforts.
    """
    from .config import parse_thinking

    parsed = (
        parse_thinking(configured)
        if configured is None or isinstance(configured, str) else configured
    )
    if parsed is None or not supports_thinking(model):
        return None
    return parsed


def will_think(model: Any, setting: Any) -> bool:
    """Whether the model that answers first will spend tokens thinking.

    Decides the answer room a budget keeps free. An unset level is not "no":
    it leaves the model on its own default, which for the local gemma is on.
    Nor is `off` always "no": a model with no off switch gets its lowest level.
    """
    profile = _profile(_members(model)[0])
    if profile.get('thinking_always_enabled', False):
        return True
    if not profile.get('supports_thinking', False):
        return False
    if setting is None:
        return bool(profile.get('thinking_enabled_by_default', False))
    return setting is not False
