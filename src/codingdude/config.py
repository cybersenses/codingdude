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
"""CodingDude configuration: model lineup and shell, stored under the home directory."""

from __future__ import annotations

import logging
import os
import re
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlparse

from pydantic import BaseModel, Field, ValidationError, field_validator

from .agent_caps import (
    DEFAULT_CACHE_RETENTION,
    CacheSpec,
    parse_cache_retention,
    validate_cache_settings,
)
from .functions import FUNCTIONS
from .project_key import project_root


def _default_config_toml(lineup: ModelLineup) -> str:
    return (
        '# CodingDude configuration. Edit freely; missing values fall back to defaults.\n'
        '[models]\n'
        f'main = "{lineup.main}"\n'
        f'subagent = "{lineup.subagent}"\n'
        f'fallback = "{lineup.fallback}"\n'
        '# Thinking depth is per role, not global (R114): the main agent runs\n'
        '# under the `main` role, and each specialist has its own entry.\n'
        '# Levels: minimal | low | medium | high | xhigh | off\n'
        '# [models.functions.main]\n'
        '# thinking = "medium"\n'
        '# Per-model context windows in tokens (#463). Keyed by "provider:model"\n'
        '# or any unique substring of it (longest key wins). Unlike the legacy\n'
        '# context_limit below, a per-model entry cannot be inherited by a model\n'
        '# it was never measured for.\n'
        '# context_limits = { "local:qwen3-8b" = 24576, "deepseek" = 128000 }\n'
        '# Max model requests per run (pydantic-ai default 50 is too low for\n'
        '# long agentic sessions)\n'
        '# request_limit = 500\n'
        '# Hard ceilings applied to every agent.run() call (R94-B).\n'
        '# Enforced BEFORE the next request, so the call is refused instead of\n'
        '# a note added after the spend. Each agent.run() gets its own\n'
        '# allowance; the cumulative session total is --budget / the Budget Cap.\n'
        '# Both unset by default. max_cost_usd needs a priced model to be\n'
        '# enforceable; max_total_tokens always is.\n'
        '# max_cost_usd = 2.00\n'
        '# max_total_tokens = 2000000\n'
        '# Per-request context compaction + prompt caching (R91): stub oversized\n'
        '# old tool returns before every model request; cache the prompt prefix.\n'
        '# compact_per_request = true\n'
        '# MCP tool schemas on demand instead of in every request (#464): the\n'
        '# model asks for a server\'s tools once, so their schemas cost nothing\n'
        '# until then. Set false only for a model that cannot drive tool search.\n'
        '# defer_mcp_tools = true\n'
        '# false | true | retention tier ("5m" | "30m" | "1h" | "12h").\n'
        '# "1h" outlives the 1800s ask timeout; unsupported tiers snap down to\n'
        '# the nearest tier the provider has (implicit-cache models ignore it).\n'
        '# prompt_cache = "1h"\n'
        '# Cache the growing conversation too, not just the static prefix.\n'
        '# prompt_cache_messages = true\n'
        '# Provider-specific cache settings, taking precedence over prompt_cache\n'
        '# for their provider (e.g. { bedrock_cache_messages = "1h" }); one of\n'
        '# anthropic_cache* / bedrock_cache* / openrouter_cache* / openai_cache*.\n'
        '# prompt_cache_settings = {}\n'
        '\n[shell]\n'
        '# "bash" (Git Bash) or "powershell"\n'
        'default = "bash"\n'
        '\n[planning]\n'
        '# Mirror tickets/roadmap items to GitHub issues via gh (best-effort)\n'
        'github_mirror = true\n'
        '\n[covering]\n'
        '# Seconds the covering tests of an edited file may spend (#496).\n'
        '# The nearest covering test files run until the budget is spent;\n'
        '# the rest are named as left for the full run, never run here.\n'
        '# budget_seconds = 30\n'
        '\n[telemetry]\n'
        '# Export agent traces (one span per model and tool call) to a LOCAL OTLP\n'
        '# collector. Nothing is sent to Logfire, so no token is needed and run\n'
        '# prompts stay on this machine. Off by default.\n'
        '# enabled = false\n'
        '# otlp_endpoint = "http://127.0.0.1:4318"\n'
        '# service_name = "codingdude"\n'
        '# otel-desktop-viewer UI + query port (the in-app Traces panel reads\n'
        '# through it; 4318 above accepts spans and cannot be queried)\n'
        '# viewer_endpoint = "http://127.0.0.1:8000"\n'
    )


@dataclass(frozen=True)
class FunctionModelConfig:
    """Operator-configurable knobs for one cognitive function (DE-7a #298):
    model + thinking only. Capability (tool policy) is registry-locked in
    functions.py — the operator tunes cost/quality, never what a function
    may do."""

    model: str | None = None
    thinking: str | None = None


@dataclass(frozen=True)
class ModelLineup:
    """Ordered model fallback lineup with per-model provider binding."""
    main: str
    subagent: str
    fallback: str
    # Optional endpoint override for the fallback provider, e.g. the GLM
    # coding-plan endpoint (https://api.z.ai/api/coding/paas/v4) for
    # coding-plan keys that are not valid against the normal Z.AI API.
    fallback_base_url: str | None = None
    # Vision-capable model for image input (e.g. "zai:glm-5v"). Image prompts
    # route here; None disables image input.
    vision: str | None = None
    # Thinking depth is per ROLE: `[models.functions.<name>] thinking`.
    # There is no global level here (R114) — a level on the lineup was the
    # fallback for every function *and* the main agent's own, which made
    # "who is thinking" unanswerable and let one knob turn off roles that
    # needed it. Retired; a config still setting it fails fast at load.
    # Max response tokens (None = provider default). Increase if the model
    # hits the provider token limit before finishing its response.
    max_tokens: int | None = None
    # Context window (tokens) override for the main model. None = inferred
    # from the model name (see context.model_limit_for). Drives compaction
    # timing and the UI context meter.
    #
    # #463: this is a ROLE-scoped legacy alias, and the role is "whatever
    # `main` currently is". Prefer `context_limits` below — a window keyed by
    # the model it actually describes, which cannot be inherited by a model
    # that was never measured. Charged only when the endpoint cannot be asked
    # and no per-model entry exists (see context.model_limit_for).
    context_limit: int | None = None
    # Context windows (tokens) per model, keyed by `provider:model` or any
    # unique substring of it; the longest matching key wins, so
    # `inkling-2-mini-sq-10` beats a bare `inkling` when both are present.
    # Matching normalises BOTH sides to the bare model name, because a run
    # resolves a model whose name is bare (`qwen3-8b`) while config speaks
    # `local:qwen3-8b` — either spelling matches the other.
    # Wins over everything, including the endpoint probe — the escape hatch
    # for a server whose advertised n_ctx is not the window you want to
    # budget (or a provider that cannot be asked at all). Keys contain ':', so
    # they must be quoted TOML keys:
    #   context_limits = { "local:qwen3-8b" = 24576, "deepseek" = 128000 }
    context_limits: dict[str, int] | None = None
    # Ship MCP tool schemas on demand instead of in every request (#464).
    # MCP is half the fixed per-request tax: 21,228 estimated tokens over 80
    # tools across four servers, charged whether or not the run touches MCP.
    # With this on, the model is told the tools exist only after asking
    # (pydantic-ai's `search_tools`), so the schemas are revealed on demand.
    # Turn it off for a model that cannot drive tool search: it loses reach
    # into MCP, which is worse than paying the tax.
    defer_mcp_tools: bool = True
    # Max model requests per run. pydantic-ai defaults to 50, which a long
    # agentic session exhausts; raise it so long runs aren't cut off.
    request_limit: int = 500
    # Hard ceilings applied to every agent.run() call (R94-B #346). Unlike
    # [delegation].max_cost_usd these are enforced *before* the next request —
    # pydantic-ai raises, the call is refused, rather than a note appended
    # after the money is spent.
    # Scope, precisely: each `agent.run()` gets its own allowance, because the
    # auxiliary agents do not share the run's usage accumulator. The cumulative
    # total across a run is what the session Budget Cap over `db.session_usage`
    # enforces. Do not read these as "this run cannot spend more than $N".
    # None = no ceiling, which is the default and the previous behaviour.
    # `max_cost_usd` can only be enforced when pydantic-ai can price the
    # model (it warns and enforces nothing otherwise); `max_total_tokens`
    # needs no pricing, so it is the ceiling that always holds.
    max_cost_usd: float | None = None
    max_total_tokens: int | None = None
    # Tokens one answer may think for (`repetition.thinking_limit`): None = the
    # built-in limit for a model on this computer, 0 = no limit.
    max_thinking_tokens: int | None = None
    # Per-request context compaction (R91 #337): before EVERY model request,
    # when the token estimate crosses `compact_at`, oversized/old tool
    # returns are stubbed (LLM-free; parts never dropped). Set false to
    # restore run-start-only compaction.
    compact_per_request: bool = True
    # Prompt caching (R91 #337/#338): unified `cache` ModelSettings via
    # pydantic-ai's Caching capability — cached prefixes read at ~0.1x cost
    # from the second request on (no-op on implicit-cache models).
    # False disables it; a retention tier ("5m"|"30m"|"1h"|"12h") snaps to
    # the nearest tier the provider supports (agent_caps.cache_capabilities).
    prompt_cache: CacheSpec = DEFAULT_CACHE_RETENTION
    # Also cache the growing conversation, not only the static prefix. The
    # one-shot agents (reviewer, grader, summariser, extractor, auditor,
    # vision, delegate) always use the prefix-only profile: their
    # conversations are never re-read, so a conversation breakpoint would be
    # a 1.25x write for nothing (agent_caps.ONE_SHOT).
    prompt_cache_messages: bool = True
    # Provider-specific cache settings, e.g. { bedrock_cache_messages = "1h" }.
    # Any of them take precedence over `prompt_cache` for their provider
    # (pydantic-ai precedence rule); keys are validated at load so a typo
    # fails loudly instead of being ignored by the translation layer.
    prompt_cache_settings: dict[str, object] = field(default_factory=dict)
    # Cost rates per model (R10): name-or-substring -> USD per 1M tokens.
    # e.g. pricing = { deepseek-v4-pro = { input = 0.27, output = 1.1 } }
    # Models without an entry are 'unpriced' (tokens-only accounting).
    pricing: dict[str, dict[str, float]] | None = None
    # Per-function model/thinking overrides (DE-7a #298), from
    # [models.functions.<name>] tables. Empty = today's behavior: every
    # function staffs the subagent slot.
    functions: dict[str, FunctionModelConfig] = field(default_factory=dict)


# Providers the UI may suggest for model binding; the prefix before ':' in
# "provider:model". Any OTHER prefix is valid too when the user has defined a
# matching [providers.<name>] entry (#212) — this list is native pydantic-ai
# support plus the built-in trio, used for suggestions and error messages.
KNOWN_PROVIDERS = (
    'deepseek', 'zai', 'openai', 'anthropic', 'google', 'github',
    'groq', 'mistral', 'ollama', 'bedrock',
)


@dataclass(frozen=True)
class CatalogProvider:
    """One curated PROVIDER_CATALOG entry (R84a): the pick-from-a-list data
    behind the Settings UI's add-provider flow.

    Facts are verified against the installed pydantic-ai provider sources,
    not docs from memory. Entries whose provider module needs an optional
    SDK this install lacks (groq, mistral, cohere, xai, bedrock) are
    deliberately absent — a catalog entry that cannot load would fail
    exactly at the run the user configured it for; 'custom' is the escape
    hatch for those and for anything unlisted.

    `base_url` is stored with a new entry when the provider needs explicit
    routing (the OpenAI-compatible aggregators) or has exactly one canonical
    endpoint (GitHub Models — which also dodges pydantic-ai's GitHubProvider
    reading GITHUB_API_KEY, a name our legacy storage does not inject).
    Native providers keep None so infer_model builds them.
    """

    label: str
    env_var: str | None
    base_url: str | None = None
    needs_key: bool = True
    smoke_url: str | None = None
    # GitHub Models proves a PAT with a GET on the profile endpoint — its
    # inference base_url takes a different shape and cannot prove the token.
    smoke_profile: bool = False
    # zai: a bare entry (no stored base_url) prefers the lineup's
    # fallback_base_url — the GLM Coding Plan endpoint split that
    # _lineup_warnings also flags.
    smoke_prefers_fallback_base_url: bool = False
    note: str = ''
    #: The provider's own page for making a key, opened from Settings.
    key_url: str | None = None


PROVIDER_CATALOG: dict[str, CatalogProvider] = {
    'zai': CatalogProvider(
        label='Z.AI (GLM)', env_var='ZAI_API_KEY',
        key_url='https://z.ai/manage-apikey/apikey-list',
        smoke_url='https://api.z.ai/api/paas/v4',
        smoke_prefers_fallback_base_url=True,
        note='GLM Coding Plan keys need the coding-plan endpoint — see the lineup warning.',
    ),
    'deepseek': CatalogProvider(
        label='DeepSeek', env_var='DEEPSEEK_API_KEY',
        key_url='https://platform.deepseek.com/api_keys',
        smoke_url='https://api.deepseek.com/v1'),
    'openai': CatalogProvider(
        label='OpenAI', env_var='OPENAI_API_KEY',
        key_url='https://platform.openai.com/api-keys',
        smoke_url='https://api.openai.com/v1'),
    'anthropic': CatalogProvider(
        label='Anthropic (Claude)', env_var='ANTHROPIC_API_KEY',
        key_url='https://platform.claude.com/settings/keys',
        note='Native provider; the key smoke test does not apply (no OpenAI-compatible endpoint).'),
    'google': CatalogProvider(
        label='Google (Gemini)', env_var='GOOGLE_API_KEY',
        key_url='https://aistudio.google.com/apikey',
        note='GEMINI_API_KEY is accepted too; native provider (no key smoke test).'),
    'github': CatalogProvider(
        label='GitHub Models', env_var='GITHUB_API_KEY',
        key_url='https://github.com/settings/tokens',
        base_url='https://models.github.ai/inference',
        smoke_url='https://api.github.com/user',
        smoke_profile=True,
        note='A personal access token works. Stored keys default to the GITHUB_PAT env name unless env_var is set — new entries from this UI set GITHUB_API_KEY.'),
    'ollama': CatalogProvider(
        label='Ollama (local)', env_var=None,
        base_url='http://localhost:11434/v1', needs_key=False,
        note='Local server; no key needed. Adjust the base URL if your server is elsewhere.'),
    'openrouter': CatalogProvider(
        label='OpenRouter', env_var='OPENROUTER_API_KEY',
        key_url='https://openrouter.ai/settings/keys',
        base_url='https://openrouter.ai/api/v1',
        smoke_url='https://openrouter.ai/api/v1'),
    'together': CatalogProvider(
        label='Together AI', env_var='TOGETHER_API_KEY',
        key_url='https://api.together.ai/settings/api-keys',
        base_url='https://api.together.xyz/v1',
        smoke_url='https://api.together.xyz/v1'),
    'fireworks': CatalogProvider(
        label='Fireworks AI', env_var='FIREWORKS_API_KEY',
        key_url='https://app.fireworks.ai/settings/users/api-keys',
        base_url='https://api.fireworks.ai/inference/v1',
        smoke_url='https://api.fireworks.ai/inference/v1'),
    'cerebras': CatalogProvider(
        label='Cerebras', env_var='CEREBRAS_API_KEY',
        key_url='https://cloud.cerebras.ai/',
        base_url='https://api.cerebras.ai/v1',
        smoke_url='https://api.cerebras.ai/v1'),
    'moonshotai': CatalogProvider(
        label='Moonshot AI (Kimi)', env_var='MOONSHOTAI_API_KEY',
        key_url='https://platform.moonshot.ai/console/api-keys',
        base_url='https://api.moonshot.ai/v1',
        smoke_url='https://api.moonshot.ai/v1'),
    'nebius': CatalogProvider(
        label='Nebius AI Studio', env_var='NEBIUS_API_KEY',
        key_url='https://tokenfactory.nebius.com/settings/api-keys',
        base_url='https://api.studio.nebius.com/v1',
        smoke_url='https://api.studio.nebius.com/v1'),
    'sambanova': CatalogProvider(
        label='SambaNova', env_var='SAMBANOVA_API_KEY',
        key_url='https://cloud.sambanova.ai/apis',
        base_url='https://api.sambanova.ai/v1',
        smoke_url='https://api.sambanova.ai/v1'),
}


def provider_catalog_payload() -> list[dict]:
    """JSON-safe catalog for GET /config/models (R84a): sorted, no secrets."""
    return [
        {
            'name': name,
            'label': e.label,
            'env_var': e.env_var,
            'base_url': e.base_url,
            'needs_key': e.needs_key,
            'note': e.note,
            'key_url': e.key_url,
        }
        for name, e in sorted(PROVIDER_CATALOG.items())
    ]

# Built-in providers keep their historical env-var names; custom providers
# default to <NAME>_API_KEY unless their [providers.<name>] table overrides
# `env_var`.
_LEGACY_ENV_VARS = {
    'zai': 'ZAI_API_KEY', 'deepseek': 'DEEPSEEK_API_KEY', 'github': 'GITHUB_PAT',
}

_THINKING_OFF_WORDS = ('off', 'none', 'false', 'disabled')


class FunctionModelIn(BaseModel):
    """One [models.functions.<name>] entry (DE-7a #298): only model and
    thinking are operator-configurable; the tool policy is registry-locked
    (functions.py) and any other key is rejected here."""

    model_config = {'extra': 'forbid'}

    model: str | None = None
    thinking: str | None = None

    @field_validator('model')
    @classmethod
    def _check_model_ref(cls, v: str | None) -> str | None:
        if v and ':' not in v:
            raise ValueError(
                f'{v!r} is not a provider-bound model — use "provider:model" '
                f'(e.g. "zai:glm-5.3"); built-in providers: {KNOWN_PROVIDERS}, '
                'or any name you have defined under [providers.<name>]'
            )
        return v

    @field_validator('thinking')
    @classmethod
    def _check_thinking_level(cls, v: str | None) -> str | None:
        if v is None or v == '':
            return None
        val = v.strip().lower()
        if val not in THINKING_LEVELS and val not in _THINKING_OFF_WORDS:
            raise ValueError(
                f'invalid thinking level {v!r}; use one of {THINKING_LEVELS} or off'
            )
        return val


class ModelLineupIn(BaseModel):
    """Validated model-lineup payload for PUT /config/models (R50).

    Boundary validation: every field is checked here so an invalid save can
    never reach config.toml and brick the next boot.
    """

    model_config = {'extra': 'forbid'}

    main: str
    subagent: str
    fallback: str
    fallback_base_url: str | None = None
    vision: str | None = None
    max_tokens: int | None = Field(default=None, ge=1)
    context_limit: int | None = Field(default=None, ge=1)
    # #463: per-model windows. Positive token counts only — a 0 or a negative
    # would collapse the budget to the 1-token floor (ContextManager.available)
    # and compact every history to nothing.
    context_limits: dict[str, int] | None = None
    # #464: on-demand MCP schemas (see ModelLineup.defer_mcp_tools).
    defer_mcp_tools: bool = True
    request_limit: int = Field(default=500, ge=1)
    max_cost_usd: float | None = Field(default=None, gt=0)
    max_total_tokens: int | None = Field(default=None, gt=0)
    max_thinking_tokens: int | None = Field(default=None, ge=0)
    compact_per_request: bool = True
    prompt_cache: CacheSpec = DEFAULT_CACHE_RETENTION
    prompt_cache_messages: bool = True
    prompt_cache_settings: dict[str, object] = Field(default_factory=dict)
    pricing: dict[str, dict[str, float]] | None = None
    functions: dict[str, FunctionModelIn] | None = None

    @field_validator('prompt_cache', mode='before')
    @classmethod
    def _check_prompt_cache(cls, v: object) -> object:
        """Reject a bad retention tier with our own message (R91 #338).

        pydantic-ai's own `snap_cache_retention` raises on an unknown tier at
        the first model request; validating here means a bad save is refused
        at the boundary instead of bricking the next run.
        """
        if v is None:
            return DEFAULT_CACHE_RETENTION
        try:
            return parse_cache_retention(v)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator('prompt_cache_settings')
    @classmethod
    def _check_prompt_cache_settings(cls, v: dict[str, object]) -> dict[str, object]:
        try:
            return validate_cache_settings(v)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator('functions')
    @classmethod
    def _check_function_names(
        cls, v: dict[str, FunctionModelIn] | None,
    ) -> dict[str, FunctionModelIn] | None:
        if v is None:
            return None
        unknown = set(v) - set(FUNCTIONS)
        if unknown:
            raise ValueError(
                f'unknown function(s) {sorted(unknown)}; the fixed registry '
                f'is {sorted(FUNCTIONS)} (functions.py)'
            )
        return v

    @field_validator('main', 'subagent', 'fallback', 'vision')
    @classmethod
    def _check_model_ref(cls, v: str | None) -> str | None:
        if v and ':' not in v:
            raise ValueError(
                f'{v!r} is not a provider-bound model — use "provider:model" '
                f'(e.g. "zai:glm-5.3"); built-in providers: {KNOWN_PROVIDERS}, '
                'or any name you have defined under [providers.<name>]'
            )
        return v

    @field_validator('pricing')
    @classmethod
    def _check_pricing(cls, v: dict[str, dict[str, float]] | None):
        if v is None:
            return None
        for model, rates in v.items():
            unknown = set(rates) - {'input', 'output'}
            if unknown:
                raise ValueError(f'pricing[{model}]: unknown keys {sorted(unknown)}')
        return v

    @field_validator('context_limits')
    @classmethod
    def _check_context_limits(cls, v: dict[str, int] | None) -> dict[str, int] | None:
        """#463: refuse a window that would disable the guard it sizes.

        Shares `parse_context_limits` with the config.toml load path — one
        rule for both boundaries, so a value the file accepts is a value a
        save accepts.
        """
        return parse_context_limits(v, where='context_limits')


def models_payload(config: Config) -> dict:
    """JSON-safe config view for GET /config/models: lineup + masked keys.

    Provider keys are surfaced as SECRET_MASK when set (never the value) and
    None when absent. The sentinel is what the UI echoes back on save; the
    PUT path ignores it, so a full round-trip cannot clobber a stored key.

    #212: providers are user-defined. `provider_defs` carries the non-secret
    definition fields (base_url, env_var) so the UI can edit them;
    `provider_prefixes` is the suggestion list for model bindings (built-in
    providers plus every configured custom one).
    """
    providers: dict[str, str | None] = {}
    provider_defs: dict[str, dict] = {}
    for name, d in config.providers.items():
        providers[name] = SECRET_MASK if provider_effective_key(name, d) else None
        defs = {k: getattr(d, k) for k in ('base_url', 'env_var')
                if getattr(d, k)}
        if defs:
            provider_defs[name] = defs

    return {
        'models': {
            'main': config.models.main,
            'subagent': config.models.subagent,
            'fallback': config.models.fallback,
            'fallback_base_url': config.models.fallback_base_url,
            'vision': config.models.vision,
            'max_tokens': config.models.max_tokens,
            'context_limit': config.models.context_limit,
            # #463: without it a GET -> PUT round-trip wipes the per-model map.
            'context_limits': config.models.context_limits,
            'request_limit': config.models.request_limit,
            # R94-B #346: without these Settings cannot show a cap, and
            # a GET -> PUT round-trip would silently clear one.
            'max_cost_usd': config.models.max_cost_usd,
            'max_total_tokens': config.models.max_total_tokens,
            'max_thinking_tokens': config.models.max_thinking_tokens,
            'compact_per_request': config.models.compact_per_request,
            # #464: carried like every other field — dropping it here reset
            # on-demand MCP schemas on any project that pins a `[models]`
            # override, the failure R94-B #346 fixed for the ceilings.
            'defer_mcp_tools': config.models.defer_mcp_tools,
            'prompt_cache': config.models.prompt_cache,
            'prompt_cache_messages': config.models.prompt_cache_messages,
            'prompt_cache_settings': config.models.prompt_cache_settings,
            'pricing': config.models.pricing,
        },
        # DE-7a (#298): per-function operator config + the registry specs
        # (locked tool policy + recommended setup) the Settings panel
        # and the manual render.
        'functions': {
            name: {'model': entry.model, 'thinking': entry.thinking}
            for name, entry in config.models.functions.items()
        },
        'function_specs': [
            {
                'name': spec.name,
                'tool_policy': list(spec.tool_policy),
                'recommended': spec.recommended,
            }
            for spec in FUNCTIONS.values()
        ],
        'providers': providers,
        'provider_defs': provider_defs,
        'provider_prefixes': sorted(set(KNOWN_PROVIDERS) | set(config.providers)),
        # R84a: curated pick-from-a-list entries for the add-provider flow.
        'provider_catalog': provider_catalog_payload(),
        'coding_plan_url': CODING_PLAN_BASE_URL,
        'thinking_levels': THINKING_LEVELS,
        'warnings': _lineup_warnings(config.models),
    }


SECRET_MASK = ''.join(('__', 'codingdude_key', '_set__'))
"""Sentinel echoed by GET in place of a stored provider key. The PUT path
treats it as "unchanged" — this is the property that keeps a Settings
round-trip from ever writing a masked placeholder over a real key."""


_PROVIDER_NAME_OK = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]*$')
_PROVIDER_FIELDS = ('api_key', 'base_url', 'env_var')


def _sync_env_keys(names: set, old_providers: dict, new_providers: dict) -> None:
    """Keep the running process's env in sync with a provider save (#212).

    apply_provider_keys setdefault-ed stored keys into os.environ; without
    this, updating or clearing a key in the UI leaves the OLD value winning
    (env beats stored) until the process restarts. For every touched
    provider, an env value that a stored key injected is retracted and the
    new stored key re-applied. A genuine user-set env var that differs from
    any stored key is never touched (and keeps winning, by design).
    """
    old_defs = _parse_providers(old_providers)
    new_defs = _parse_providers(new_providers)
    for name in names:
        for d in (old_defs.get(name), new_defs.get(name)):
            if d and d.api_key:
                var = d.env_var or provider_env_var(name)
                if os.environ.get(var) == d.api_key:
                    os.environ.pop(var, None)
        new = new_defs.get(name)
        if new and new.api_key:
            os.environ.setdefault(
                new.env_var or provider_env_var(name), new.api_key)


def save_provider_keys(home: Path, patch: dict) -> dict[str, bool]:
    """Merge provider definitions into config.toml's [providers] section.

    Per-entry semantics (#212):
    - str: SECRET_MASK -> ignored; ''/None -> key cleared; other -> key stored
      (existing base_url/env_var preserved).
    - dict: {api_key?, base_url?, env_var?} merged; SECRET_MASK api_key is
      ignored; null/'' fields are cleared; an empty result deletes the entry.
    - None: the whole provider entry is deleted.

    Returns presence booleans for every touched provider (never values).
    """
    config_path = home / 'config.toml'
    try:
        raw = tomllib.loads(config_path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        raw = {}
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(
            f'existing config.toml is not valid TOML ({exc}); '
            'refusing to overwrite it — fix or remove the file first'
        ) from exc

    providers = dict(raw.get('providers') or {})
    old_providers = dict(providers)
    for name, value in patch.items():
        if not _PROVIDER_NAME_OK.match(name or ''):
            raise ValueError(
                f'invalid provider name {name!r}: use letters, digits, - or _')
        if value is None:
            providers.pop(name, None)
        elif isinstance(value, str):
            if value == SECRET_MASK:
                continue
            if value == '':
                _clear_provider_key(providers, name)
            else:
                _set_provider_key(providers, name, value)
        elif isinstance(value, dict):
            unknown = set(value) - set(_PROVIDER_FIELDS)
            if unknown:
                raise ValueError(
                    f'provider {name}: unknown fields {sorted(unknown)}')
            existing = _as_table(providers.get(name))
            merged = dict(existing)
            for field, v in value.items():
                if field == 'api_key' and v == SECRET_MASK:
                    continue
                if v is None or v == '':
                    merged.pop(field, None)
                else:
                    merged[field] = v
            if merged:
                providers[name] = merged
            else:
                providers.pop(name, None)
        else:
            raise ValueError(f'provider {name}: expected string, table or null')

    if providers:
        raw['providers'] = providers
    else:
        raw.pop('providers', None)

    import tomli_w

    tmp = config_path.with_suffix('.toml.tmp')
    tmp.write_text(tomli_w.dumps(raw), encoding='utf-8')
    tmp.replace(config_path)
    _sync_env_keys(set(patch), old_providers, providers)
    return {name: bool(providers.get(name)) for name in sorted(set(patch))}


def _as_table(entry) -> dict:
    """Normalize a stored provider entry (string shorthand or table) to a dict."""
    if isinstance(entry, dict):
        return {k: v for k, v in entry.items() if k in _PROVIDER_FIELDS}
    if isinstance(entry, str) and entry:
        return {'api_key': entry}
    return {}


def _set_provider_key(providers: dict, name: str, value: str) -> None:
    table = _as_table(providers.get(name))
    table['api_key'] = value
    providers[name] = table if len(table) > 1 else value  # keep shorthand form


def _clear_provider_key(providers: dict, name: str) -> None:
    table = _as_table(providers.get(name))
    table.pop('api_key', None)
    if table:
        providers[name] = table  # keep the definition, drop the key
    else:
        providers.pop(name, None)


# #320: the legacy smoke-endpoint map is gone — PROVIDER_CATALOG.smoke_url
# (plus the smoke_profile / smoke_prefers_fallback_base_url fields) is the
# single table verify_provider_keys consults.


def is_local_url(url: str | None) -> bool:
    """Is this endpoint on this computer? Those servers rarely want a key."""
    from urllib.parse import urlsplit

    return urlsplit(url or '').hostname in ('localhost', '127.0.0.1', '::1')


def verify_provider_keys(
    config: Config, timeout_s: float = 8.0, transport=None,
    only: str | None = None,
) -> dict[str, dict]:
    """Auth smoke: one minimal request per configured provider.

    Catches a clobbered/placeholder key in the Settings tab instead of at the
    next run. `transport` is injectable for tests (default: http.client).
    Returns {provider: {'configured', 'ok', 'status', 'detail'}} — no secrets.
    `only` checks that one provider and leaves the rest alone.

    A server on this computer that has no key is asked for its model list
    instead: there is no key to prove, and a chat request would make it load a
    model.

    #212: providers are user-defined. Each entry is tested against its
    base_url, or the catalog's canonical smoke endpoint (R84a) when none is
    stored; a provider with no known endpoint is reported configured but
    untested. #320: the catalog is the single smoke table — the former
    _LEGACY_SMOKE_URLS parallel map and the name == 'zai'/'github' special
    cases are catalog fields now.
    """
    from urllib.parse import urlsplit

    def _http(url: str, headers: dict, body: dict | None) -> tuple[int, str]:
        import http.client
        import json as _json

        parts = urlsplit(url)
        host = parts.hostname or ''
        loopback = host in ('localhost', '127.0.0.1', '::1')
        if parts.scheme not in ('https', 'http'):
            return 0, f'unsupported url scheme: {parts.scheme!r}'
        if parts.scheme == 'http' and not loopback:
            # Local OpenAI-compatible endpoints (Ollama, LM Studio) are the
            # common http case; anything else must be https.
            return 0, 'non-https url rejected (http allowed only on localhost)'
        payload = _json.dumps(body).encode() if body is not None else None
        conn_cls = (
            http.client.HTTPSConnection if parts.scheme == 'https'
            else http.client.HTTPConnection)
        conn = conn_cls(parts.netloc, timeout=timeout_s)
        path = parts.path or '/'
        try:
            conn.request('POST' if payload is not None else 'GET', path,
                         body=payload, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read(300).decode('utf-8', 'replace')
        except OSError as exc:
            return 0, str(exc)
        finally:
            conn.close()

    send = transport or _http

    def _chat(base_url: str, key: str) -> tuple[int, str]:
        return send(base_url.rstrip('/') + '/chat/completions', {
            'Authorization': f'Bearer {key}', 'Content-Type': 'application/json',
        }, {'model': 'smoke', 'messages': [{'role': 'user', 'content': 'hi'}], 'max_tokens': 1, 'stream': False})

    def _result(name: str, key: str | None) -> dict:
        d = config.providers.get(name, ProviderDef())
        if not key and is_local_url(d.base_url):
            status, detail = send((d.base_url or '').rstrip('/') + '/models', {}, None)
            return {'configured': True, 'ok': status == 200,
                    'status': status or None,
                    'detail': None if status == 200 else detail[:200]}
        if not key:
            return {'configured': False, 'ok': False, 'status': None,
                    'detail': 'no key'}
        catalog = PROVIDER_CATALOG.get(name)
        if catalog is not None and catalog.smoke_profile:
            # Profile-kind providers (GitHub Models): a personal-access token
            # is proven with a GET on the profile endpoint — the inference
            # base_url cannot prove the token.
            profile_url = catalog.smoke_url or ''
            if not profile_url:
                return {'configured': True, 'ok': None, 'status': None,
                        'detail': 'no smoke_url configured — not tested'}
            status, detail = send(profile_url, {'Authorization': f'Bearer {key}'}, None)
            return {'configured': True, 'ok': status == 200, 'status': status,
                    'detail': None if status == 200 else detail[:200]}
        # A catalog provider saved without an explicit base_url is
        # smoke-tested against its canonical endpoint instead of 'untested'.
        base = d.base_url
        if not base and catalog is not None:
            if catalog.smoke_prefers_fallback_base_url:
                base = config.models.fallback_base_url
            base = base or catalog.smoke_url
        if not base:
            return {'configured': True, 'ok': None, 'status': None,
                    'detail': 'no base_url configured — not tested'}
        status, detail = _chat(base, key)
        # 400/404 = auth passed but the smoke model name isn't on the plan.
        ok = status in (200, 400, 404)
        return {'configured': True, 'ok': ok, 'status': status,
                'detail': None if ok else detail[:200]}

    # Configured providers, plus legacy ones whose env key alone is set.
    names = dict(config.providers)
    env = os.environ
    for legacy, env_name in _LEGACY_ENV_VARS.items():
        if legacy not in names and env.get(env_name):
            names[legacy] = ProviderDef()
    return {name: _result(name, provider_effective_key(name, d))
            for name, d in sorted(names.items()) if only in (None, name)}


def provider_api_root(
    name: str, d: ProviderDef | None, fallback_base_url: str | None,
) -> str:
    """The OpenAI-compatible root `/models` hangs off, or '' for none.

    The stored base_url wins, then the coding-plan endpoint for a provider that
    prefers it, then the catalog's canonical root.
    """
    catalog = PROVIDER_CATALOG.get(name)
    base = d.base_url if d is not None else None
    if not base and catalog is not None:
        if catalog.smoke_prefers_fallback_base_url:
            base = fallback_base_url
        base = base or catalog.base_url or catalog.smoke_url
    return (base or '').rstrip('/')


def provider_models_endpoint(
    name: str, d: ProviderDef | None, fallback_base_url: str | None,
) -> tuple[str, dict[str, str]] | None:
    """`(root, headers)` for asking a provider about its models, or None.

    None when there is no endpoint to ask, when a key is needed and missing, or
    when the key would travel over plain http to another machine.
    """
    from urllib.parse import urlsplit

    root = provider_api_root(name, d, fallback_base_url)
    parts = urlsplit(root)
    local = parts.hostname in ('localhost', '127.0.0.1', '::1')
    if not (parts.scheme == 'https' or (parts.scheme == 'http' and local)):
        return None
    key = provider_effective_key(name, d if d is not None else ProviderDef())
    catalog = PROVIDER_CATALOG.get(name)
    if not key and not local and (catalog is None or catalog.needs_key):
        return None
    return root, {'Authorization': f'Bearer {key}'} if key else {}


def list_provider_models(
    config: Config, timeout_s: float = 10.0, transport=None,
) -> dict[str, dict]:
    """Reachable-model ids per configured provider (#321 lineup picker).

    One GET {root}/models per OpenAI-compatible provider — the catalog marks
    native providers (anthropic/google) by having no endpoint to ask, so they
    report `ok None` and free-text stays. Root resolution mirrors
    verify_provider_keys: the stored base_url wins, then the coding-plan
    fallback for providers that prefer it, then the catalog's canonical
    root. `transport` is injectable for tests (default: http.client, same
    (url, headers, body) signature as the smoke probe). Returns
    {provider: {'configured', 'ok', 'status', 'detail', 'models', 'details'}}
    — ids sorted, no secrets, read-only (no config writes). `details` maps each
    id to what is known about it (`model_catalog.describe_model`). Providers are
    asked side by side, so one that is down costs its own timeout, not a queue.
    """
    import json as _json
    from concurrent.futures import ThreadPoolExecutor
    from urllib.parse import urlsplit

    from .context import _limit_from_models_entry, _props_context_length
    from .model_catalog import describe_model

    def _get(url: str, headers: dict, _body: None) -> tuple[int, str]:
        import http.client

        parts = urlsplit(url)
        host = parts.hostname or ''
        loopback = host in ('localhost', '127.0.0.1', '::1')
        if parts.scheme not in ('https', 'http'):
            return 0, f'unsupported url scheme: {parts.scheme!r}'
        if parts.scheme == 'http' and not loopback:
            # Local OpenAI-compatible endpoints (Ollama, LM Studio) are the
            # common http case; anything else must be https.
            return 0, 'non-https url rejected (http allowed only on localhost)'
        conn_cls = (
            http.client.HTTPSConnection if parts.scheme == 'https'
            else http.client.HTTPConnection)
        conn = conn_cls(parts.netloc, timeout=timeout_s)
        try:
            conn.request('GET', parts.path or '/', headers=headers)
            resp = conn.getresponse()
            # Model catalogs are the largest bodies this endpoint sees
            # (openrouter: hundreds of entries, several KB each).
            from .context import MODELS_BODY_LIMIT

            return resp.status, resp.read(MODELS_BODY_LIMIT).decode(
                'utf-8', 'replace')
        except OSError as exc:
            return 0, str(exc)
        finally:
            conn.close()

    send = transport or _get

    def _root(name: str, d: ProviderDef) -> str:
        return provider_api_root(
            name, d, config.models.fallback_base_url) + '/models'

    def _result(name: str, key: str | None, d: ProviderDef) -> dict:
        catalog = PROVIDER_CATALOG.get(name)
        root = _root(name, d)
        local = is_local_url(root)
        needs_key = not local and (catalog.needs_key if catalog is not None else True)
        if needs_key and not key:
            return {'configured': False, 'ok': None, 'status': None,
                    'detail': 'no key', 'models': []}
        if not root[:-len('/models')]:
            return {'configured': True, 'ok': None, 'status': None,
                    'detail': 'no OpenAI-compatible endpoint — not listed',
                    'models': []}
        headers = {'Authorization': f'Bearer {key}'} if key else {}
        status, body = send(root, headers, None)
        if status != 200:
            return {'configured': True, 'ok': False, 'status': status or None,
                    'detail': body[:200], 'models': []}
        try:
            payload = _json.loads(body)
        except ValueError:
            return {'configured': True, 'ok': False, 'status': status,
                    'detail': 'unexpected /models response shape', 'models': []}
        if not isinstance(payload, dict):
            # A JSON array (or scalar) has no data member — same graceful
            # shape-error path as malformed JSON, never a crash (evaluator
            # nit, #321 follow-up).
            return {'configured': True, 'ok': False, 'status': status,
                    'detail': 'unexpected /models response shape', 'models': []}
        data = payload.get('data') or []
        entries = {str(m['id']): m for m in data
                   if isinstance(m, dict) and m.get('id')}
        # llama.cpp may state its window beside the list rather than in it.
        window = (
            _props_context_length(send, root[:-len('/models')])
            if local and any(
                _limit_from_models_entry(m) is None for m in entries.values())
            else None
        )
        return {
            'configured': True, 'ok': True, 'status': status, 'detail': None,
            'models': sorted(entries),
            'details': {
                mid: describe_model(
                    name, m, native=not d.base_url,
                    limits=config.models.context_limits, fallback_window=window)
                for mid, m in entries.items()
            },
        }

    # Configured providers, plus legacy ones whose env key alone is set —
    # the same population verify_provider_keys probes.
    names = dict(config.providers)
    env = os.environ
    for legacy, env_name in _LEGACY_ENV_VARS.items():
        if legacy not in names and env.get(env_name):
            names[legacy] = ProviderDef()
    if not names:
        return {}
    with ThreadPoolExecutor(min(8, len(names))) as pool:
        results = pool.map(
            lambda item: _result(
                item[0], provider_effective_key(*item), item[1]),
            sorted(names.items()))
        return {name: {'details': {}, **result}
                for name, result in zip(sorted(names), results, strict=True)}


CODING_PLAN_BASE_URL = 'https://api.z.ai/api/coding/paas/v4'


def _lineup_warnings(lineup: ModelLineup) -> list[str]:
    """Advisories about a lineup that will likely misbehave.

    Z.AI has two subscription plans with different endpoints: coding-plan keys
    are rejected by the standard API, so a zai fallback without an explicit
    base url will fail (or bill the wrong plan) as soon as it is used.
    """
    out: list[str] = []
    if lineup.fallback.startswith('zai:') and not lineup.fallback_base_url:
        out.append(
            f'Your backup model is {lineup.fallback}. If your Z.AI key comes '
            'from the GLM Coding Plan, choose that plan under Connections, or '
            'Z.AI will reject it.'
        )
    return out


def save_models(home: Path, payload: dict) -> dict:
    """Validate and persist the model lineup; returns the merged lineup dict.

    Merge semantics, not replacement: only the fields present in the payload
    change. An explicit null clears a field; an omitted field keeps its stored
    value. Clients post whatever they render, so a replacing write silently
    erased settings the UI never showed — notably `fallback_base_url`, the
    GLM coding-plan endpoint, which drops z.ai back onto the standard API
    (coding-plan keys are rejected there).

    The merged result is what gets validated (not the fragment), so a partial
    save is checked against the lineup it produces. Every other config.toml
    section (shell, providers, delegation) is left untouched, and validation
    happens before any write, so a bad payload cannot brick the next boot.
    """
    config_path = home / 'config.toml'
    try:
        raw = tomllib.loads(config_path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        raw = {}
    except tomllib.TOMLDecodeError as exc:
        # Writing from an empty dict here once replaced the user's ENTIRE
        # config — provider API keys included — with a models-only file.
        raise ValueError(
            f'existing config.toml is not valid TOML ({exc}); '
            'refusing to overwrite it — fix or remove the file first'
        ) from exc

    patch = dict(payload or {})
    unknown = set(patch) - set(ModelLineupIn.model_fields)
    if unknown:
        raise ValueError(f'unknown model settings: {sorted(unknown)}')

    merged = dict(raw.get('models') or {})
    known = {k: v for k, v in merged.items() if k in ModelLineupIn.model_fields}
    known.update(patch)
    try:
        validated = ModelLineupIn(**{**_default_lineup_dict(), **known})
    except ValidationError as exc:
        raise ValueError(str(exc)) from exc

    for name in patch:
        value = getattr(validated, name)
        if value is None:
            merged.pop(name, None)
        elif name == 'functions':
            # DE-7a: entries arrive as FunctionModelIn models — serialize
            # to plain TOML tables (None fields dropped; an all-None entry
            # stays as an empty table so the function override is visible).
            merged[name] = {
                fname: {
                    k: v for k, v in entry_model_dump(entry).items()
                    if v is not None
                }
                for fname, entry in value.items()
            }
        else:
            merged[name] = value
    raw['models'] = merged

    import tomli_w

    text = tomli_w.dumps(raw)
    tmp = config_path.with_suffix('.toml.tmp')
    tmp.write_text(text, encoding='utf-8')
    tmp.replace(config_path)
    return merged


def _default_lineup_dict() -> dict:
    """Default lineup as a plain dict — fills required fields a patch omits."""
    from dataclasses import asdict

    return {k: v for k, v in asdict(Config.defaults().models).items() if v is not None}


def entry_model_dump(entry) -> dict:
    """FunctionModelIn -> plain dict, tolerating either model or plain-dict
    input (save_models validates merged fragments that may still be dicts)."""
    if isinstance(entry, dict):
        return entry
    return entry.model_dump()


def _parse_functions(raw: dict) -> dict[str, FunctionModelConfig]:
    """[models.functions.<name>] tables -> FunctionModelConfig map (DE-7a).

    Fail-fast (the [trace] deltas precedent): an unknown function name, an
    unknown key, a model without its provider prefix, or an invalid
    thinking level raises at load — a misconfigured function profile must
    never silently staff a run with the wrong model. Per-project overrides
    keep the #210 warn-and-fall-back contract instead (apply_project_models).
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(
            f'config.toml [models.functions]: expected tables per function,'
            f' got {type(raw).__name__}'
        )
    out: dict[str, FunctionModelConfig] = {}
    for name, entry in raw.items():
        if name not in FUNCTIONS:
            raise ValueError(
                f'config.toml [models.functions.{name}]: unknown function;'
                f' the fixed registry is {sorted(FUNCTIONS)} (functions.py)'
            )
        if not isinstance(entry, dict):
            raise ValueError(
                f'config.toml [models.functions.{name}]: expected a table,'
                f' got {type(entry).__name__}'
            )
        unknown = set(entry) - {'model', 'thinking'}
        if unknown:
            raise ValueError(
                f'config.toml [models.functions.{name}]: unknown keys'
                f' {sorted(unknown)} — only model and thinking are'
                ' operator-configurable (tool policy is registry-locked)'
            )
        model = entry.get('model')
        if model is not None and ':' not in model:
            raise ValueError(
                f'config.toml [models.functions.{name}]: {model!r} is not a'
                ' provider-bound model — use "provider:model"'
            )
        thinking = entry.get('thinking')
        if thinking is not None:
            thinking = str(thinking).strip().lower()
            if (
                thinking not in THINKING_LEVELS
                and thinking not in _THINKING_OFF_WORDS
            ):
                raise ValueError(
                    f'config.toml [models.functions.{name}]: invalid thinking'
                    f' level {entry.get("thinking")!r}; use one of'
                    f' {THINKING_LEVELS} or off'
                )
        out[name] = FunctionModelConfig(model=model, thinking=thinking)
    return out


THINKING_LEVELS = ('minimal', 'low', 'medium', 'high', 'xhigh')
ThinkingLevel = Literal['minimal', 'low', 'medium', 'high', 'xhigh']
ThinkingSetting = bool | ThinkingLevel


def parse_thinking(value: str | None) -> ThinkingSetting | None:
    """Config string -> pydantic-ai `thinking` setting (bool | level | None)."""
    if value is None or value == '':
        return None
    val = value.strip().lower()
    if val in ('off', 'none', 'false', 'disabled'):
        return False
    if val in THINKING_LEVELS:
        return cast(ThinkingLevel, val)
    raise ValueError(f'invalid thinking level {value!r}; use one of {THINKING_LEVELS} or off')


@dataclass(frozen=True)
class DelegationConfig:
    """Budget ceiling for one `delegate` call (R13): the subagent is aborted
    with a readable tool result instead of burning the session budget."""

    max_requests: int = 40
    max_cost_usd: float | None = None
    #: How many children one fan-out runs at a time (R111 DE-9, 1..4).
    max_parallel: int = 2


@dataclass(frozen=True)
class CoveringConfig:
    """What the covering tests run after a group of edits may spend (#496).

    A budget in seconds, not a file count: a count cannot see what a test file
    costs, and the nearest few covering files of a hub module cost minutes.
    """

    budget_seconds: int = 30


@dataclass(frozen=True)
class ShellConfig:
    """Shell command allow/deny policy configuration."""
    default: str = 'bash'


@dataclass(frozen=True)
class PlanningConfig:
    """Planning-surface options (R53). `github_mirror` auto-mirrors tickets and
    roadmap items to GitHub issues via the gh CLI (best-effort, never blocks
    local writes; requires a github.com origin remote and gh auth)."""
    github_mirror: bool = True


@dataclass(frozen=True)
class ProviderDef:
    """One user-defined provider (#212): an OpenAI-compatible endpoint.

    `api_key` is the config-stored key (env var wins at resolution time —
    see provider_effective_key); `base_url` routes `name:model` bindings to
    this endpoint; `env_var` overrides the default <NAME>_API_KEY name.
    """
    api_key: str | None = None
    base_url: str | None = None
    env_var: str | None = None


def provider_env_var(name: str) -> str:
    """Env var holding this provider's key: legacy names for the built-in
    trio, <NAME>_API_KEY (sanitized) for user-defined providers."""
    if name in _LEGACY_ENV_VARS:
        return _LEGACY_ENV_VARS[name]
    sanitized = re.sub(r'[^A-Z0-9]+', '_', name.upper()).strip('_')
    return f'{sanitized}_API_KEY'


def provider_effective_key(name: str, d: ProviderDef) -> str | None:
    """The key actually used: env var wins over the stored value."""
    return os.environ.get(d.env_var or provider_env_var(name)) or d.api_key


#: Fallback for an endpoint whose `/models` says nothing about thinking (what it
#: does report wins: `capabilities.thinking_support_for`).
#: Reasoning-effort levels each known local (custom) model accepts, keyed by a
#: lowercased substring of the model name (longest match wins). The unified
#: `thinking` setting is clamped to the closest accepted level instead of being
#: sent verbatim — a model that rejects some levels (Bonsai accepts only
#: low/medium/xhigh) would otherwise 400 on high/minimal/off.
_LOCAL_REASONING_EFFORTS: dict[str, frozenset[str]] = {
    'bonsai': frozenset({'low', 'medium', 'xhigh'}),
    # gemma 4 12B served by the magnitude framework on :10100. Its /models
    # advertises none|high only (default high, not mandatory). "medium" is
    # accepted by the server but behaves like high, so the advertised pair is
    # the honest pin. Measured: reference/research/local-model-capabilities.md
    'gemma-4-12b': frozenset({'none', 'high'}),
}


def local_reasoning_efforts(model_name: str) -> frozenset[str] | None:
    """Accepted reasoning_effort levels for a known local model, else None.

    Keys are lowercased substrings of the model name; the longest match wins.
    When not None, the model's OpenAI profile pins these efforts so pydantic-ai
    clamps the configured thinking level to the closest one the model accepts.
    """
    name = str(model_name).lower()
    best: frozenset[str] | None = None
    best_len = 0
    for key, efforts in _LOCAL_REASONING_EFFORTS.items():
        if key in name and len(key) > best_len:
            best, best_len = efforts, len(key)
    return best


@dataclass(frozen=True)
class TraceConfig:
    """Trace streaming-delta recording mode (R79 #291).

    compact: adjacent same-type delta events coalesce into fewer lines
    (bounded crash-loss: at most one flush window of tokens). full: one
    line per delta, byte-identical to pre-R79 traces. The live UI emit
    path is per-token in both modes.
    """

    deltas: str = 'compact'  # 'compact' | 'full'
    flush_bytes: int = 4096
    flush_ms: float = 250.0


@dataclass(frozen=True)
class TelemetryConfig:
    """OpenTelemetry export for agent runs (R93-C).

    Traces go to a *local* OTLP collector; nothing is sent to Logfire
    (`send_to_logfire=False`), so no token is involved and prompts stay on the
    machine. Off by default: an absent collector must not be what breaks a run.
    """

    enabled: bool = False
    otlp_endpoint: str = 'http://127.0.0.1:4318'
    service_name: str = 'codingdude'
    #: R100: the viewer's *HTTP* port, where its query API lives (`POST /rpc`).
    #: Deliberately separate from ``otlp_endpoint``: 4318 accepts spans and
    #: cannot be queried, and the two ports can be remapped independently.
    viewer_endpoint: str = 'http://127.0.0.1:8000'


def _reject_non_positive(value, where: str) -> None:
    """Shared guard for an optional numeric ceiling (R94-B #346).

    `bool` is rejected explicitly: `True` is an `int` in Python, so a `true`
    typed into a numeric key would otherwise silently become a ceiling of 1.
    Strings are rejected too — the same class of config typo (`"false"`,
    `"500"`) that made `bool("false")` read as True elsewhere in this file.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(
            f'{where}: must be a positive number or unset; got {value!r}'
        )
    if value <= 0:
        raise ValueError(f'{where}: must be greater than zero; got {value!r}')


def validate_optional_cost(value, where: str) -> float | None:
    """An optional positive USD ceiling for one run (R94-B #346)."""
    if value is None:
        return None
    _reject_non_positive(value, where)
    return float(value)


#: The most children one fan-out may run at a time, whatever the config says.
MAX_PARALLEL_CEILING = 4


def validate_budget_seconds(value, where: str) -> int:
    """The covering-test budget: a positive whole number of seconds (#496)."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(
            f'{where}: must be a whole number of seconds greater than 0; '
            f'got {value!r}')
    return value


def validate_max_parallel(value, where: str) -> int:
    """How many children run at once: a whole number, 1..4 (R111 DE-9)."""
    if (isinstance(value, bool) or not isinstance(value, int)
            or not 1 <= value <= MAX_PARALLEL_CEILING):
        raise ValueError(
            f'{where}: must be a whole number from 1 to '
            f'{MAX_PARALLEL_CEILING}; got {value!r}')
    return value


def validate_thinking_tokens(value: object) -> int | None:
    """0 means no limit here, so it is not an error as in the other ceilings."""
    if value is None or (isinstance(value, int) and not isinstance(value, bool)
                         and value >= 0):
        return value
    raise ValueError(f'config.toml [models] max_thinking_tokens: {value!r} is not '
                     'a whole number of tokens (0 = no limit)')


def validate_optional_tokens(value, where: str) -> int | None:
    """An optional positive token ceiling for one run (R94-B #346)."""
    if value is None:
        return None
    _reject_non_positive(value, where)
    if int(value) != value:
        raise ValueError(
            f'{where}: must be a whole number of tokens; got {value!r}'
        )
    return int(value)


def parse_context_limits(raw, where: str = 'config.toml [models] context_limits') -> dict[str, int] | None:
    """Validate a per-model context-window map (#463): key -> positive tokens.

    One definition for both boundaries — the config.toml load path and the
    PUT /config/models save path — so a map the file accepts is a map the UI
    accepts. Zero and negatives are refused rather than clamped: a 0 window
    collapses `ContextManager.available` to its 1-token floor and compacts
    every history to nothing, silently.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(
            f'{where}: expected a table of "model = tokens",'
            f' got {type(raw).__name__}'
        )
    out: dict[str, int] = {}
    for name, tokens in raw.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError(
                f'{where}: model keys must be non-empty strings; got {name!r}'
            )
        if isinstance(tokens, bool) or not isinstance(tokens, int):
            raise ValueError(
                f'{where}[{name!r}]: expected a whole token count; got {tokens!r}'
            )
        if tokens < 1:
            raise ValueError(
                f'{where}[{name!r}]: must be at least 1 token; got {tokens}'
            )
        out[name.strip()] = tokens
    return out or None


def validate_otlp_endpoint(value, where: str) -> str:
    """An http(s) URL for a local OTel endpoint: the collector, or the viewer.

    Rejects a malformed endpoint loudly at this seam; `load_config` catches it
    and decides the consequence per key — a bad `otlp_endpoint` switches tracing
    off, a bad `viewer_endpoint` only breaks the read path (R100).
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{where}: must be a non-empty http(s) URL')
    endpoint = value.strip()
    if not endpoint.startswith(('http://', 'https://')):
        raise ValueError(
            f'{where}: {value!r} must start with http:// or https://'
        )
    # The prefix check alone let `http://127.0.0.1:abc` through, and reading
    # `.port` on that raises ValueError — so a malformed endpoint surfaced as a
    # 500 from /telemetry/status instead of a config error at this seam.
    try:
        parsed = urlparse(endpoint)
        _explicit_port = parsed.port  # reading it is the check: raises on 'abc'
    except ValueError as exc:
        raise ValueError(f'{where}: {value!r} has an unusable port: {exc}') from exc
    if not parsed.hostname:
        raise ValueError(f'{where}: {value!r} names no host')
    return endpoint


def coerce_bool(value, where: str) -> bool:
    """A real TOML boolean, not `bool()` of whatever arrived.

    `bool('false')` is True, so one pair of stray quotes in config.toml would
    silently enable the feature it was meant to disable.
    """
    if isinstance(value, bool):
        return value
    raise ValueError(f'{where}: expected true or false, got {value!r}')


@dataclass(frozen=True)
class Config:
    """Top-level CodingDude configuration assembled from config home + environment."""
    models: ModelLineup
    shell: ShellConfig
    providers: dict[str, ProviderDef] = field(default_factory=dict)
    delegation: DelegationConfig = field(default_factory=DelegationConfig)
    planning: PlanningConfig = field(default_factory=PlanningConfig)
    trace: TraceConfig = field(default_factory=TraceConfig)
    telemetry: TelemetryConfig = field(default_factory=TelemetryConfig)
    covering: CoveringConfig = field(default_factory=CoveringConfig)

    @classmethod
    def defaults(cls) -> Config:
        return cls(
            models=ModelLineup(
                main='deepseek:deepseek-v4-pro',
                subagent='deepseek:deepseek-v4-flash',
                fallback='zai:glm-5.3',
            ),
            shell=ShellConfig(default='bash'),
            providers={},
        )


def config_home() -> Path:
    """Resolve the CodingDude config home directory (override via env)."""
    return Path(os.environ.get('CODEDUDE_HOME', Path.home() / '.codingdude'))


def worker_log_path(session_id: str, home: Path | None = None) -> Path:
    """Where a worker mirrors its lifecycle log (R31).

    Keyed on session id, not run id: uv's venv python.exe is a trampoline, so
    the worker's own os.getpid() differs from the server-recorded Popen pid,
    while the session id is the one tag both sides know before it boots.

    #369: one definition, so the server can read the file the worker wrote
    instead of inferring a path — the worker used to hardcode
    ~/.codingdude/logs while the server honoured CODEDUDE_HOME.
    """
    return (home or config_home()) / 'logs' / f'worker-{session_id[:16]}.log'


def load_config(home: Path | None = None) -> Config:
    """Load config from `home` (default: CODEDUDE_HOME / ~/.codingdude).

    Creates the directory and a default config.toml on first use; an existing
    file is read as-is, with missing values falling back to defaults.
    """
    home = home or config_home()
    config_path = home / 'config.toml'
    defaults = Config.defaults()

    if not config_path.exists():
        home.mkdir(parents=True, exist_ok=True)
        config_path.write_text(
            _default_config_toml(defaults.models), encoding='utf-8'
        )
        return defaults

    try:
        raw = tomllib.loads(config_path.read_text(encoding='utf-8'))
    except (tomllib.TOMLDecodeError, OSError) as exc:
        logging.getLogger(__name__).warning(
            'invalid config.toml (%s); using defaults', exc
        )
        return defaults
    models = raw.get('models', {})
    # R114: thinking is per role now. A config that still sets the old global
    # key must say so out loud rather than silently keep a level that decides
    # nothing — that silence is how the main agent ended up with a setting no
    # role could explain.
    if 'thinking' in models:
        raise ValueError(
            'config.toml [models] thinking was retired in favour of per-role '
            'levels: put it under [models.functions.main] thinking (and '
            'per specialist as needed) - see functions.py for the registry'
        )
    shell = raw.get('shell', {})
    providers = raw.get('providers', {})
    delegation_raw = raw.get('delegation', {})
    delegation = DelegationConfig(
        max_requests=delegation_raw.get(
            'max_requests', defaults.delegation.max_requests),
        max_cost_usd=validate_optional_cost(
            delegation_raw.get('max_cost_usd', defaults.delegation.max_cost_usd),
            where='config.toml [delegation] max_cost_usd',
        ),
        max_parallel=validate_max_parallel(
            delegation_raw.get('max_parallel', defaults.delegation.max_parallel),
            where='config.toml [delegation] max_parallel',
        ),
    )
    planning_raw = raw.get('planning', {})
    if not isinstance(planning_raw, dict):
        logging.getLogger(__name__).warning(
            'config.toml [planning]: unsupported shape; ignored')
        planning_raw = {}
    planning = PlanningConfig(
        github_mirror=bool(planning_raw.get(
            'github_mirror', defaults.planning.github_mirror)),
    )
    trace_raw = raw.get('trace', {})
    if not isinstance(trace_raw, dict):
        logging.getLogger(__name__).warning(
            'config.toml [trace]: unsupported shape; ignored')
        trace_raw = {}
    deltas = trace_raw.get('deltas', defaults.trace.deltas)
    if deltas not in ('compact', 'full'):
        raise ValueError(
            f'config.toml [trace] deltas: {deltas!r} — must be "compact" or "full"'
        )
    telemetry_raw = raw.get('telemetry', {})
    if not isinstance(telemetry_raw, dict):
        logging.getLogger(__name__).warning(
            'config.toml [telemetry]: unsupported shape; ignored')
        telemetry_raw = {}
    # Tracing is optional telemetry: every malformed [telemetry] value degrades
    # to "off" with one warning, never to a dead worker (#341 contract). The
    # boolean is validated the same way as the endpoint — a quoted "false" is a
    # typo, not a reason to stop the session that could still run untraced.
    enabled = False
    try:
        enabled = coerce_bool(
            telemetry_raw.get('enabled', defaults.telemetry.enabled),
            where='config.toml [telemetry] enabled',
        )
    except ValueError as exc:
        logging.getLogger(__name__).warning('%s - tracing disabled', exc)
    otlp_endpoint = defaults.telemetry.otlp_endpoint
    try:
        otlp_endpoint = validate_otlp_endpoint(
            telemetry_raw.get('otlp_endpoint', otlp_endpoint),
            where='config.toml [telemetry] otlp_endpoint',
        )
    except ValueError as exc:
        # A typo must degrade to "off", never stop the worker that runs the
        # session (#341 contract).
        logging.getLogger(__name__).warning('%s - tracing disabled', exc)
        enabled = False
    service_name = str(telemetry_raw.get(
        'service_name', defaults.telemetry.service_name)).strip()
    if not service_name:
        logging.getLogger(__name__).warning(
            'config.toml [telemetry] service_name: empty — using %r',
            defaults.telemetry.service_name,
        )
        service_name = defaults.telemetry.service_name
    # R100: the viewer's query endpoint. A typo here breaks the in-app Traces
    # panel and nothing else, so it degrades to the default with a warning —
    # unlike otlp_endpoint above, it must never switch tracing off.
    viewer_endpoint = defaults.telemetry.viewer_endpoint
    try:
        viewer_endpoint = validate_otlp_endpoint(
            telemetry_raw.get('viewer_endpoint', viewer_endpoint),
            where='config.toml [telemetry] viewer_endpoint',
        )
    except ValueError as exc:
        logging.getLogger(__name__).warning('%s - using %s', exc, viewer_endpoint)
    telemetry = TelemetryConfig(
        enabled=enabled,
        otlp_endpoint=otlp_endpoint,
        service_name=service_name,
        viewer_endpoint=viewer_endpoint,
    )
    covering_raw = raw.get('covering', {})
    if not isinstance(covering_raw, dict):
        logging.getLogger(__name__).warning(
            'config.toml [covering]: unsupported shape; ignored')
        covering_raw = {}
    covering = CoveringConfig(
        budget_seconds=validate_budget_seconds(
            covering_raw.get(
                'budget_seconds', defaults.covering.budget_seconds),
            where='config.toml [covering] budget_seconds',
        ),
    )
    config = Config(
        models=ModelLineup(
            main=models.get('main', defaults.models.main),
            subagent=models.get('subagent', defaults.models.subagent),
            fallback=models.get('fallback', defaults.models.fallback),
            fallback_base_url=models.get('fallback_base_url', defaults.models.fallback_base_url),
            vision=models.get('vision', defaults.models.vision),
            max_tokens=models.get('max_tokens', defaults.models.max_tokens),
            context_limit=models.get('context_limit', defaults.models.context_limit),
            context_limits=parse_context_limits(
                models.get('context_limits', defaults.models.context_limits)),
            request_limit=models.get('request_limit', defaults.models.request_limit),
            max_cost_usd=validate_optional_cost(
                models.get('max_cost_usd', defaults.models.max_cost_usd),
                where='config.toml [models] max_cost_usd',
            ),
            max_total_tokens=validate_optional_tokens(
                models.get('max_total_tokens', defaults.models.max_total_tokens),
                where='config.toml [models] max_total_tokens',
            ),
            max_thinking_tokens=validate_thinking_tokens(
                models.get('max_thinking_tokens', defaults.models.max_thinking_tokens)),
            compact_per_request=models.get(
                'compact_per_request', defaults.models.compact_per_request),
            defer_mcp_tools=bool(models.get(
                'defer_mcp_tools', defaults.models.defer_mcp_tools)),
            prompt_cache=parse_cache_retention(
                models.get('prompt_cache', defaults.models.prompt_cache),
                where='config.toml [models] prompt_cache',
            ),
            prompt_cache_messages=bool(models.get(
                'prompt_cache_messages', defaults.models.prompt_cache_messages)),
            prompt_cache_settings=validate_cache_settings(
                models.get('prompt_cache_settings')),
            pricing=models.get('pricing', defaults.models.pricing),
            functions=_parse_functions(models.get('functions')),
        ),
        shell=ShellConfig(default=shell.get('default', defaults.shell.default)),
        providers=_parse_providers(providers),
        delegation=delegation,
        planning=planning,
        trace=TraceConfig(
            deltas=deltas,
            flush_bytes=int(trace_raw.get(
                'flush_bytes', defaults.trace.flush_bytes)),
            flush_ms=float(trace_raw.get('flush_ms', defaults.trace.flush_ms)),
        ),
        telemetry=telemetry,
        covering=covering,
    )
    apply_provider_keys(config)
    return config


def _parse_providers(raw: dict) -> dict[str, ProviderDef]:
    """[providers] table -> ProviderDef map (#212).

    Accepts the legacy string shorthand (`zai = "key"`) and full tables
    (`[providers.openrouter] api_key/base_url/env_var`).
    """
    out: dict[str, ProviderDef] = {}
    for name, value in (raw or {}).items():
        if isinstance(value, str):
            if value:
                out[name] = ProviderDef(api_key=value)
        elif isinstance(value, dict):
            out[name] = ProviderDef(
                api_key=value.get('api_key'),
                base_url=value.get('base_url'),
                env_var=value.get('env_var'),
            )
        else:
            logging.getLogger(__name__).warning(
                'config.toml [providers].%s: unsupported shape %s; ignored',
                name, type(value).__name__)
    return out


def apply_provider_keys(config: Config) -> None:
    """Config-stored keys are the low-precedence fallback; env vars win."""
    for name, d in config.providers.items():
        if d.api_key:
            os.environ.setdefault(d.env_var or provider_env_var(name), d.api_key)


def load_project_config(workdir: Path) -> dict:
    """Per-project overrides from `.codingdude.toml` in the Workdir.

    Currently: shell (str or table), `[fleet].gate` (#483, returned as
    `fleet_gate`), `[kickoff]`, and the `[models]` table (#210). The
    models dict is returned raw — validation lives in
    apply_project_models, which merges it over the global lineup.
    """
    path = workdir / '.codingdude.toml'
    if not path.exists():  # a session's copy lacks the file when git does
        path = project_root(workdir) / '.codingdude.toml'
    if not path.exists():
        return {}
    raw = tomllib.loads(path.read_text(encoding='utf-8'))
    out: dict = {}
    shell = raw.get('shell')
    # Accept the documented top-level string (`shell = "powershell"`) and the
    # global-config table shape (`[shell] default = ...` / `[shell] shell = ...`).
    if isinstance(shell, str):
        out['shell'] = shell
    elif isinstance(shell, dict):
        value = shell.get('default') or shell.get('shell')
        if value:
            out['shell'] = value
    models = raw.get('models')
    if isinstance(models, dict):
        out['models'] = models
    fleet = raw.get('fleet')
    if isinstance(fleet, dict) and 'gate' in fleet:
        gate = fleet['gate']
        if isinstance(gate, str) and gate.strip():
            out['fleet_gate'] = gate.strip()
        else:
            logging.getLogger(__name__).warning(
                '.codingdude.toml [fleet] gate: expected a command, got %r; '
                'ignored', gate)
    kickoff = raw.get('kickoff')
    if isinstance(kickoff, dict):
        texts = {
            k: v for k, v in kickoff.items() if isinstance(v, str) and v.strip()
        }
        dropped = sorted(set(kickoff) - set(texts))
        if dropped:
            logging.getLogger(__name__).warning(
                '.codingdude.toml [kickoff]: non-text values ignored: %s', dropped)
        if texts:
            out['kickoff'] = texts
    return out


def apply_project_models(config: Config, workdir: Path) -> Config:
    """Overlay the project's `[models]` overrides onto the global lineup (#210).

    Field-wise merge: only keys present in `.codingdude.toml` win; everything
    else keeps the global config.toml value. The merged result is validated
    (ModelLineupIn) before use — an invalid project override logs a warning
    and leaves the global lineup in place, mirroring load_config's
    fail-safe handling of a broken global config.toml.
    """
    project_models = load_project_config(workdir).get('models')
    if not project_models:
        return config
    unknown = set(project_models) - set(ModelLineupIn.model_fields)
    if unknown:
        logging.getLogger(__name__).warning(
            'project .codingdude.toml [models]: unknown keys %s ignored',
            sorted(unknown))
        project_models = {
            k: v for k, v in project_models.items() if k in ModelLineupIn.model_fields}
    if not project_models:
        return config
    current = {
        'main': config.models.main,
        'subagent': config.models.subagent,
        'fallback': config.models.fallback,
        'fallback_base_url': config.models.fallback_base_url,
        'vision': config.models.vision,
        'max_tokens': config.models.max_tokens,
        'context_limit': config.models.context_limit,
        # #463: carried like every other field — dropping it here reset the
        # per-model windows on any project that pins a `[models]` override,
        # the same failure R94-B #346 fixed for the ceilings.
        'context_limits': config.models.context_limits,
        'request_limit': config.models.request_limit,
        # R94-B #346: carried like every other field. Dropping these here reset
        # both ceilings to None on any project with a `[models]` override — a
        # configured cap that silently vanished.
        'max_cost_usd': config.models.max_cost_usd,
        'max_total_tokens': config.models.max_total_tokens,
        'max_thinking_tokens': config.models.max_thinking_tokens,
        'compact_per_request': config.models.compact_per_request,
        # #464: carried like every other field — dropping it here flipped MCP
        # schemas back to eager on any project that pins a `[models]` override.
        'defer_mcp_tools': config.models.defer_mcp_tools,
        'prompt_cache': config.models.prompt_cache,
        'prompt_cache_messages': config.models.prompt_cache_messages,
        'prompt_cache_settings': config.models.prompt_cache_settings,
        'pricing': config.models.pricing,
        # plain dicts: FunctionModelIn validates dict entries; a project
        # override that doesn't touch functions keeps the global ones
        'functions': {
            name: {'model': entry.model, 'thinking': entry.thinking}
            for name, entry in config.models.functions.items()
        },
    }
    merged = {k: v for k, v in {**current, **project_models}.items() if v is not None}
    try:
        validated = ModelLineupIn(**merged)
    except ValidationError as exc:
        logging.getLogger(__name__).warning(
            'project .codingdude.toml [models] invalid (%s); using global lineup', exc)
        return config
    new_models = ModelLineup(
        main=validated.main,
        subagent=validated.subagent,
        fallback=validated.fallback,
        fallback_base_url=validated.fallback_base_url,
        vision=validated.vision,
        max_tokens=validated.max_tokens,
        context_limit=validated.context_limit,
        context_limits=validated.context_limits,
        request_limit=validated.request_limit,
        max_cost_usd=validated.max_cost_usd,
        max_total_tokens=validated.max_total_tokens,
        max_thinking_tokens=validated.max_thinking_tokens,
        compact_per_request=validated.compact_per_request,
        defer_mcp_tools=validated.defer_mcp_tools,
        prompt_cache=validated.prompt_cache,
        prompt_cache_messages=validated.prompt_cache_messages,
        prompt_cache_settings=validated.prompt_cache_settings,
        pricing=validated.pricing,
        functions={
            name: FunctionModelConfig(
                model=entry.model, thinking=entry.thinking)
            for name, entry in (validated.functions or {}).items()
        },
    )
    return replace(config, models=new_models)
