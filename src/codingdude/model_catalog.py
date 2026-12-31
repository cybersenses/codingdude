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
"""What the Settings screen can say about each model, in one JSON shape.

A person choosing a model should not have to look up its window, its output cap
or which thinking levels it takes. The provider's own `/models` entry answers
most of that; this module turns one entry into the facts the screen shows, using
the same readers a run uses (`context`, `capabilities`), so the two agree.

A fact nobody reported is None. The screen says "unknown" rather than guessing.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

from .capabilities import ThinkingSupport

if TYPE_CHECKING:
    from .config import Config

#: Servers people commonly run on their own computer: (name, label, base_url).
#: `find_local_servers` asks each one for its model list and nothing else.
LOCAL_SERVERS: tuple[tuple[str, str, str], ...] = (
    ('ollama', 'Ollama', 'http://localhost:11434/v1'),
    ('lmstudio', 'LM Studio', 'http://127.0.0.1:1234/v1'),
    ('magnitude', 'Magnitude', 'http://127.0.0.1:10100/inference/v1'),
    ('llamacpp', 'llama.cpp', 'http://127.0.0.1:8080/v1'),
    ('vllm', 'vLLM', 'http://127.0.0.1:8000/v1'),
)


def thinking_choices(support: ThinkingSupport) -> list[str]:
    """The `thinking` config values that make a difference on this model.

    Weakest first, `off` included only where the model can really stop. Levels
    the model would round to one another appear once, under the strongest name
    config accepts: an endpoint's `max` is reached by asking for `xhigh`.
    """
    from .config import THINKING_LEVELS

    if not support.supported:
        return []
    levels = list(THINKING_LEVELS)
    if support.efforts is not None:
        levels = [
            level for level in THINKING_LEVELS
            if level in support.efforts
            or (level == 'xhigh' and 'max' in support.efforts)
        ]
    return (['off'] if support.can_turn_off else []) + levels


def native_thinking(provider: str, model: str) -> ThinkingSupport | None:
    """What pydantic-ai's own provider profile says, for a native provider."""
    from pydantic_ai.providers import infer_provider_class

    try:
        profile: dict[str, Any] = dict(
            infer_provider_class(provider).model_profile(model) or {})
    except Exception:  # noqa: BLE001 — unknown provider or missing SDK: no answer
        return None
    if 'supports_thinking' not in profile:
        return None
    always = bool(profile.get('thinking_always_enabled', False))
    efforts = profile.get('openai_reasoning_efforts')
    if provider == 'zai':
        # Z.AI rounds levels through its own table, or takes on/off only.
        if profile.get('zai_supports_reasoning_effort'):
            from .config import THINKING_LEVELS

            table = profile.get('zai_reasoning_effort_mapping') or {}
            efforts = frozenset(
                table.get(level, level) for level in THINKING_LEVELS)
        else:
            efforts = frozenset({'medium'})
        if not always:
            efforts |= {'none'}
    return ThinkingSupport(
        supported=bool(profile['supports_thinking']) or always,
        efforts=efforts,
        by_default=always or bool(profile.get('thinking_enabled_by_default')),
        mandatory=always,
    )


def _reads_images(entry: dict) -> bool | None:
    architecture = entry.get('architecture')
    modalities = (
        architecture.get('input_modalities')
        if isinstance(architecture, dict) else None
    ) or entry.get('input_modalities')
    return 'image' in modalities if isinstance(modalities, list) else None


def _text(value: object, limit: int) -> str | None:
    return value.strip()[:limit] or None if isinstance(value, str) else None


def describe_model(
    provider: str, entry: dict, *, native: bool = False,
    limits: dict[str, int] | None = None, fallback_window: int | None = None,
) -> dict:
    """The facts the Settings screen shows for one `/models` entry.

    `native` means runs reach this model through pydantic-ai's own provider, so
    its profile may fill in what the entry leaves out. `limits` is the
    operator's `context_limits`, which outranks the endpoint exactly as it does
    in a run; `fallback_window` is a window learned some other way.
    """
    from .config import local_reasoning_efforts
    from .context import (
        _completion_from_models_entry,
        _limit_from_models_entry,
        explicit_model_limit,
        known_model_limit,
    )

    model = str(entry['id'])
    name = f'{provider}:{model}'
    support = ThinkingSupport.from_models_entry(entry)
    if support is None:
        efforts = local_reasoning_efforts(name)
        if efforts is not None:
            support = ThinkingSupport(True, efforts, by_default=True)
        elif native:
            support = native_thinking(provider, model)
    return {
        'name': _text(entry.get('name'), 120),
        'description': _text(entry.get('description'), 300),
        'context': explicit_model_limit(name, limits)
        or _limit_from_models_entry(entry)
        or fallback_window or known_model_limit(name),
        'max_output': _completion_from_models_entry(entry),
        'images': _reads_images(entry),
        'thinking': None if support is None else {
            'choices': thinking_choices(support),
            'by_default': support.by_default,
        },
    }


def find_local_servers(config: Config, transport=None) -> list[dict]:
    """Model servers answering on this computer that are not connected yet.

    Only the loopback addresses in `LOCAL_SERVERS` are asked, only for their
    model list, side by side. A server that is not running is simply absent.
    """
    from urllib.parse import urlsplit

    from .context import _http_get, _read_models

    def place(url: str | None) -> tuple:
        parts = urlsplit(url or '')
        host = '127.0.0.1' if parts.hostname == 'localhost' else parts.hostname
        return host, parts.port

    connected = {place(d.base_url) for d in config.providers.values()}
    candidates = [s for s in LOCAL_SERVERS if place(s[2]) not in connected]
    if not candidates:
        return []
    with ThreadPoolExecutor(len(candidates)) as pool:
        lists = list(pool.map(
            lambda s: _read_models(transport or _http_get, s[2]), candidates))
    return [
        {'name': name, 'label': label, 'base_url': url,
         'models': sum(1 for e in entries if e.get('id'))}
        for (name, label, url), entries in zip(candidates, lists, strict=True)
        if any(e.get('id') for e in entries)
    ]
