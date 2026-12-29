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
"""Context window management: token estimation, limit monitoring, importance scoring.

Usage (from engine.run):
    cm = ContextManager(model_limit=128_000)
    stats = cm.usage(history)
    if stats.needs_compaction:
        history = compact(history)
"""
from __future__ import annotations

import copy
import time
from dataclasses import dataclass

DEFAULT_MODEL_LIMIT = 128_000
DEFAULT_COMPACT_AT = 0.80

#: Messages the request may carry before a chat template's per-message loop
#: is the failure, not the token count (R112 follow-up, 2026-12-25).
#:
#: Measured against magnitude's gemma-4-12B-it-qat (127.0.0.1:10100): 400
#: messages answered 200, 600 answered 400 `template execution exceeded step
#: limit (2000000)` from the template's own
#: `{%- for j in range(loop.index0 + 1, loop_messages|length) %}` — an O(n^2)
#: walk of the message list. The live session that hit it had 751 messages and
#: every gemma call failed that way (13/13 MODEL_FAILOVER in run 6h6ym1JrCeI),
#: however small the token budget was: the token ladder never touched message
#: COUNT. 200 leaves the template ~40k steps against the 2,000,000 limit.
MAX_HISTORY_MESSAGES = 200
CHARS_PER_TOKEN = 4
#: Ceiling on the provider-derived correction to the estimate. Measured on 380
#: local gemma requests: median 1.24, max 1.31. Above this the ratio says a
#: count was misread, not that text is that dense.
MAX_TOKEN_SCALE = 1.5
#: Correction assumed until a provider has counted a prompt: the median above.
UNMEASURED_TOKEN_SCALE = 1.25
#: Smallest estimate worth correcting from: on a short prompt the chat template's
#: framing outweighs the text (measured: a one-line prompt read as 1.5x).
MIN_CALIBRATION_TOKENS = 2_000
# Flat per-binary-item token cost (images etc.): providers bill images at a
# roughly fixed size-classed rate, NOT proportional to byte length. Never
# str() binary content — stringifying megabytes of bytes overcounts ~2000x.
IMAGE_TOKENS = 1_600
# Non-ASCII text (CJK-heavy strings): ~1 token per character in modern
# tokenizers vs 4 chars/token for English; 2 chars/token is the documented
# middle approximation. Undercounting by 2x beats undercounting by 4x.
NONASCII_CHARS_PER_TOKEN = 2

# Known context windows (tokens) by provider:model substring, most specific
# first. Anything unmatched falls back to DEFAULT_MODEL_LIMIT.
_MODEL_LIMITS: tuple[tuple[str, int], ...] = (
    ('glm-5', 200_000),
    ('glm-4.5', 128_000),
    ('glm', 128_000),
    ('deepseek-flash', 1_000_000),
    ('deepseek-v4', 1_000_000),
    ('deepseek', 128_000),
    ('claude', 200_000),
    ('gpt-4o', 128_000),
    ('gpt-5', 400_000),
    ('gemini-2', 1_000_000),
    ('gemini', 128_000),
)


def model_limit_for(
    name: str,
    override: int | None = None,
    limits: dict[str, int] | None = None,
) -> int:
    """Context window (tokens) for a `provider:model` name.

    Precedence (#463), most specific fact first:

    1. `models.context_limits` entry for this model — exact key, else the
       longest substring key. An operator statement about *this* model.
    2. A window probed from the model's own endpoint (`prime_context_lengths`)
       — measured truth from the connection. Nothing is asked here: the probe
       cache is filled once at worker boot, so this stays a dict lookup.
    3. `models.context_limit` when it applies — the legacy ROLE-scoped alias
       (`context.override_applies`). Only reached when nothing could be
       measured, so repointing `main` at a server that answers for itself no
       longer inherits the number written for the previous model (#463).
    4. The known-limits table, matched on the name.
    5. `DEFAULT_MODEL_LIMIT`.
    """
    explicit = explicit_model_limit(name, limits)
    if explicit is not None:
        return explicit
    # The cache is keyed by the configured `provider:model`, the caller passes
    # the resolved bare name (or `fallback:<a>,<b>` for a wrapper) — match on
    # the bare form rather than an exact dict get.
    probed = _match_window(name, _PROBED_LIMITS)
    if probed:
        return probed
    if override:
        return override
    known = known_model_limit(name)
    return DEFAULT_MODEL_LIMIT if known is None else known


def explicit_model_limit(name: str, limits: dict[str, int] | None) -> int | None:
    """The operator's per-model window for `name`, or None.

    Matching is on the BARE model form (`_match_window`), because the run
    resolves a model whose `model_name` is `qwen3-8b` while config speaks
    `local:qwen3-8b`. A map keyed the documented way must therefore still
    match the bare name it describes — measured defect, not a nicety: the
    first cut compared the full key against the bare name, so every
    `provider:model` key was inert at the run seam.
    """
    return _match_window(name, limits)


def bare_model_name(name: str) -> str:
    """`local:qwen3-8b` -> `qwen3-8b`; a bare name is returned unchanged.

    The one place that answers "which model is this?" for name-matching: the
    run resolves a model whose `model_name` is bare while config and the probe
    cache speak `provider:model`, so both sides of every window/override lookup
    are compared through here (measured defect in #463 — the first cut compared
    the full key against the bare name and every `provider:model` key was
    inert at the run seam).
    """
    return str(name).split(':', 1)[-1].strip().lower()


def same_model(a: str, b: str) -> bool:
    """Do two model names denote the same model?

    Config and the probe cache speak `provider:model` (`magnitude:hf:unsloth/x`)
    while a resolved model reports its bare id — which may itself contain a
    colon (`hf:unsloth/x`), so stripping the first segment from both sides is
    not enough: `bare_model_name('hf:unsloth/x')` is `unsloth/x`, which no
    longer equals the key's bare form `hf:unsloth/x` and made the probed window
    inert for such a model. A name equals another when, lowercased, they are
    identical or one is the other behind a single `provider:` segment.
    """
    left, right = str(a).strip().lower(), str(b).strip().lower()
    if not left or not right:
        return False
    if left == right:
        return True
    return left.endswith(':' + right) or right.endswith(':' + left)


def _match_window(name: str, mapping: dict | None) -> int | None:
    """The window for `name` from a name-keyed map, matched on bare names.

    Exact match first (`same_model`, so a colon inside the model id survives) —
    a definitive answer, so it returns immediately — then the longest key that
    is a substring of the bare name: the "any unique substring" rule, most
    specific first (`qwen3-8b` inside `fallback:qwen3-8b,deepseek-flash`). Both
    sides are compared bare because config and the probe cache speak
    `provider:model` while the resolved model reports only the model id
    (`override_applies` relies on the same normalisation).
    """
    if not mapping:
        return None
    bare = bare_model_name(name)
    best: tuple[int, int] | None = None
    for key, window in mapping.items():
        key_bare = bare_model_name(key)
        if not key_bare:
            continue
        if same_model(key, name):
            return window
        if key_bare in bare and (best is None or len(key_bare) > best[0]):
            best = (len(key_bare), window)
    return None if best is None else best[1]


def known_model_limit(name: str) -> int | None:
    """The known-limits table entry for `name`, or None when none matches."""
    lower = name.lower()
    for needle, limit in _MODEL_LIMITS:
        if needle in lower:
            return limit
    return None


#: Windows measured from a live endpoint, keyed by the `provider:model` name
#: the run resolves. Filled once per worker process by
#: `prime_context_lengths`; a cache read is all `model_limit_for` ever does.
_PROBED_LIMITS: dict[str, int] = {}

#: Where an advertised window can sit in an OpenAI-compatible `/models`
#: entry, in priority order. Covered: llama.cpp (`meta.n_ctx`), vLLM / strata
#: (`max_model_len`), and the flattened OpenAI-compatible shapes.
_ADVERTISED_LIMIT_KEYS: tuple[str, ...] = (
    'context_length', 'max_model_len', 'context_window', 'max_context_length',
)

#: Completion caps measured from a live endpoint, keyed like `_PROBED_LIMITS`.
#: R111: the answer room a thinking model needs is the cap its own endpoint
#: advertises, not the flat constant that fits a model which writes text
#: immediately. Measured: run 2bec7ce1fab441fb died with `Model token limit
#: (25100) exceeded before any response was generated` - 25,100 tokens of
#: thinking and no answer - on a model advertising `max_completion_tokens`
#: 32,768.
_PROBED_COMPLETIONS: dict[str, int] = {}

#: Where an advertised completion cap can sit in a `/models` entry.
_ADVERTISED_COMPLETION_KEYS: tuple[str, ...] = (
    'max_completion_tokens', 'max_output_tokens',
)

#: Answer room reserved when thinking is on and the endpoint advertises no
#: completion cap of its own. Not `COMPLETION_FLOOR_TOKENS`: a reasoning model
#: spends its allowance before the first text token, so a 1,024-token floor is
#: no floor at all for it.
THINKING_ANSWER_FLOOR_TOKENS = 8_192
#: Most answer room worth keeping free, whatever the endpoint would allow.
#: DeepSeek reports 393,216, which would take over a third of its window from
#: the history; the longest answer that finished on its own was 8,083 tokens.
MAX_ANSWER_FLOOR_TOKENS = 32_768


#: Largest `/models` body worth reading. An aggregator lists hundreds of models
#: at several KB each; cut short, the body is not JSON and reads as "nothing".
MODELS_BODY_LIMIT = 8 * 1024 * 1024
#: Longest the boot probe may hold up a run, all providers together.
PROBE_DEADLINE_S = 3.0


def _is_loopback(base_url: str) -> bool:
    from urllib.parse import urlsplit

    host = (urlsplit(base_url).hostname or '').lower()
    return host in ('localhost', '127.0.0.1', '::1')


def _http_get(url: str, headers: dict, _body: None) -> tuple[int, str]:
    """Minimal GET: (status, body). Injectable seam for the probe tests."""
    import http.client
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    cls = (
        http.client.HTTPSConnection if parts.scheme == 'https'
        else http.client.HTTPConnection
    )
    conn = cls(parts.netloc, timeout=1.5)
    path = (parts.path or '/') + (f'?{parts.query}' if parts.query else '')
    try:
        conn.request('GET', path, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read(MODELS_BODY_LIMIT).decode('utf-8', 'replace')
    finally:
        conn.close()


def _limit_from_models_entry(entry: dict) -> int | None:
    """The advertised window inside one `/models` entry, if it carries one."""
    for key in _ADVERTISED_LIMIT_KEYS:
        value = entry.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    for container in ('limit', 'meta'):
        inner = entry.get(container)
        if not isinstance(inner, dict):
            continue
        for key in ('context', 'n_ctx'):
            value = inner.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                return value
    return None


def _completion_from_models_entry(entry: dict) -> int | None:
    """The advertised completion cap inside one `/models` entry, if it has one.

    Measured on the endpoint that produced the R111 failure, the cap is one
    level down: `top_provider.max_completion_tokens` = 32,768 beside a
    top-level `context_length`. A top-level-only read found nothing and the
    floor fell back to the constant, which is the value this probe exists to
    replace.
    """
    for key in _ADVERTISED_COMPLETION_KEYS:
        value = entry.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    provider = entry.get('top_provider')
    if isinstance(provider, dict):
        for key in _ADVERTISED_COMPLETION_KEYS:
            value = provider.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                return value
    return None


def completion_limit_for(name: str) -> int | None:
    """The completion cap the endpoint advertised for `name`, or None.

    Matched on bare names like every other window lookup (`_match_window`), so
    the probe cache's `provider:model` key answers for the bare id the run
    resolves.
    """
    return _match_window(name, _PROBED_COMPLETIONS)


def thinking_answer_floor(*names: str) -> int:
    """The answer room a thinking model needs, from the model itself.

    The advertised completion cap when the endpoint states one, else
    `THINKING_ANSWER_FLOOR_TOKENS`. Smallest across the names given, because
    any member of a failover chain may serve the request and the room has to
    suit the least generous one (the same rule as the window, #467).
    """
    caps = [cap for cap in (
        completion_limit_for(name) for name in names if name
    ) if cap]
    if not caps:
        return THINKING_ANSWER_FLOOR_TOKENS
    return min(*caps, MAX_ANSWER_FLOOR_TOKENS)


def chain_answer_floor(windows: tuple[tuple[str, int], ...]) -> int:
    """The answer room to keep free against a chain's smallest window.

    R112 (live, 2026-12-25): the floor was `thinking_answer_floor(*names)` —
    the smallest advertised completion cap across the chain — and the
    `ContextManager` then charged it against the smallest WINDOW in the chain.
    With gemma (262,144 window, 32,768 advertised cap) as primary and
    deepseek-flash (128,000, a remote endpoint and so never probed) as the
    fallback, that asked a 128,000 window to keep 32,768 free: history 76,614
    left room 31,809 and the run was refused, although gemma had 165,953 of
    room and deepseek-flash 31,809 against the 8,192 default it would have
    been given on its own. Two models' numbers, paired across the chain.

    So pair each member's own allowance with its own window: every member may
    serve the request, so each one's floor comes off its own window, and what
    is left over is the room the smallest window must keep. With one member
    this is exactly `thinking_answer_floor(name)`, so the single-model budget
    is unchanged.
    """
    smallest = min(window for _, window in windows)
    spare = min(
        window - thinking_answer_floor(name) for name, window in windows
    )
    return max(1, smallest - spare)


def _read_models(send, root: str, headers: dict | None = None) -> list[dict]:
    """Every `/models` entry the endpoint lists.

    Best-effort by contract - a discovery helper must never be the reason a
    run fails - so every failure to read the endpoint is an empty list.
    """
    import http.client
    import json

    try:
        status, body = send(root + '/models', headers or {}, None)
    except (OSError, http.client.HTTPException):
        return []
    if status != 200:
        return []
    try:
        payload = json.loads(body)
    except ValueError:
        return []
    data = payload.get('data') if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return []
    return [entry for entry in data if isinstance(entry, dict)]


def _entry_for(entries: list[dict], model: str, *, guess: bool) -> dict:
    """The entry for `model`; with `guess`, the first one when no id matches.

    Guessing suits a local server that serves one model under another name. A
    cloud catalog lists many, and its first entry is some other model.
    """
    for entry in entries:
        if entry.get('id') == model:
            return entry
    return entries[0] if guess and entries else {}


def _props_context_length(send, root: str) -> int | None:
    """llama.cpp's `GET /props` window (`default_generation_settings.n_ctx`).

    The fallback for a server whose `/models` entries carry no window; the
    `/props` route sits next to `/v1`, so the version segment is stripped.
    """
    import json

    props_root = root[:-3] if root.endswith('/v1') else root
    try:
        status, body = send(props_root + '/props', {}, None)
    except OSError:
        return None
    if status != 200:
        return None
    try:
        payload = json.loads(body)
    except ValueError:
        return None
    settings = (
        payload.get('default_generation_settings')
        if isinstance(payload, dict) else None
    )
    if isinstance(settings, dict):
        n_ctx = settings.get('n_ctx')
        if isinstance(n_ctx, int) and not isinstance(n_ctx, bool) and n_ctx > 0:
            return n_ctx
    return None


def probe_model_limits(
    base_url: str,
    model: str,
    *,
    timeout: float = 1.5,
    transport=None,
) -> tuple[int | None, int | None]:
    """`(window, completion cap)` for `model` from ONE endpoint read.

    `GET {base_url}/models` answers both, and the boot probe asks per slot, so
    reading it twice per slot is a second request for a fact the first one
    already carried (measured: the boot probe's call log grew by an entry per
    slot). The window falls back to llama.cpp's `/props` (`_props_context_length`);
    a completion cap has no such fallback and stays None there - which is what
    `THINKING_ANSWER_FLOOR_TOKENS` covers.

    Returns None on anything unexpected: a discovery helper must never be the
    reason a run fails.
    """
    send = transport or _http_get
    root = base_url.rstrip('/')
    entry = _entry_for(_read_models(send, root), model, guess=True)
    window = _limit_from_models_entry(entry)
    completion = _completion_from_models_entry(entry)
    if window is None:
        window = _props_context_length(send, root)
    return window, completion


def probe_completion_limit(
    base_url: str,
    model: str,
    *,
    timeout: float = 1.5,
    transport=None,
) -> int | None:
    """Ask an OpenAI-compatible endpoint for `model`'s completion cap.

    The `THINKING_ANSWER_FLOOR_TOKENS` default covers a model whose endpoint
    states none.
    """
    _window, completion = probe_model_limits(
        base_url, model, timeout=timeout, transport=transport,
    )
    return completion


def probe_context_length(
    base_url: str,
    model: str,
    *,
    timeout: float = 1.5,
    transport=None,
) -> int | None:
    """Ask an OpenAI-compatible endpoint for this model's real window.

    `GET {base_url}/models` and read the advertised window; fall back to
    llama.cpp's `GET /props` (`default_generation_settings.n_ctx`) for servers
    that list no window at all. Returns None on anything unexpected — a
    discovery helper must never be the reason a run fails.

    """
    window, _completion = probe_model_limits(
        base_url, model, timeout=timeout, transport=transport,
    )
    return window



def _configured_names(lineup, extra: tuple[str | None, ...]) -> list[str]:
    """Every `provider:model` this process may run, once each."""
    roles = getattr(lineup, 'functions', None) or {}
    values = (
        *(getattr(lineup, slot, None)
          for slot in ('main', 'subagent', 'fallback', 'vision')),
        *(getattr(role, 'model', None) for role in roles.values()),
        *extra,
    )
    return list(dict.fromkeys(v for v in values if v and ':' in v))


def prime_context_lengths(
    lineup,
    providers: dict,
    *,
    extra: tuple[str | None, ...] = (),
    transport=None,
) -> dict[str, int]:
    """Read what every configured model supports, once per worker process.

    Window, completion cap and thinking modes all come from the provider's own
    `/models`, one read per provider. The lineup's slots and the per-role
    models are covered; `extra` adds a model picked for this run only.

    Called at worker boot — a worker is one run, so the cache is per-run truth
    and a llama-server restarted with a different `--ctx-size` is picked up on
    the next run instead of being remembered across it. Best-effort by
    contract: a model whose endpoint is down or silent stays unmeasured and
    `model_limit_for` falls through to the override / known table. Providers
    are read side by side and given `PROBE_DEADLINE_S` in total, so a dead
    cloud endpoint costs a run at most that long.

    Returns `{provider:model: window}` for what was measured (loggable).
    """
    import threading

    from .capabilities import ThinkingSupport, record_thinking
    from .config import provider_models_endpoint

    by_provider: dict[str, list[str]] = {}
    for name in _configured_names(lineup, extra):
        by_provider.setdefault(name.partition(':')[0], []).append(name)
    send = transport or _http_get
    read: dict[str, list[tuple[str, dict, int | None]]] = {}

    def probe(root: str, headers: dict, names: list[str], key: str) -> None:
        local = _is_loopback(root)
        entries = _read_models(send, root, headers)
        found = []
        for name in names:
            entry = _entry_for(entries, name.partition(':')[2], guess=local)
            window = _limit_from_models_entry(entry)
            if window is None and local:
                window = _props_context_length(send, root)
            found.append((name, entry, window))
        read[key] = found

    threads = []
    for provider, names in by_provider.items():
        endpoint = provider_models_endpoint(
            provider, (providers or {}).get(provider),
            getattr(lineup, 'fallback_base_url', None),
        )
        if endpoint is None:
            continue
        thread = threading.Thread(
            target=probe, args=(*endpoint, names, provider), daemon=True)
        thread.start()
        threads.append(thread)
    deadline = time.monotonic() + PROBE_DEADLINE_S
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))

    measured: dict[str, int] = {}
    for found in list(read.values()):
        for name, entry, window in found:
            if window:
                _PROBED_LIMITS[name] = measured[name] = window
            completion = _completion_from_models_entry(entry)
            if completion:
                _PROBED_COMPLETIONS[name] = completion
            thinking = ThinkingSupport.from_models_entry(entry)
            if thinking:
                record_thinking(name, thinking)
    return measured


def reset_probe_cache() -> None:
    """Forget measured windows (tests; also the seam for a manual re-probe)."""
    from .capabilities import reset_thinking

    _PROBED_LIMITS.clear()
    _PROBED_COMPLETIONS.clear()
    reset_thinking()


@dataclass(frozen=True)
class ContextStats:
    """Snapshot of context window usage."""

    total_tokens: int
    model_limit: int
    usage_percent: float
    message_count: int
    needs_compaction: bool
    #: Tokens of the window spent on fixed per-request overhead (system
    #: instructions, tool schemas) rather than on history.
    reserved_tokens: int = 0


class ContextManager:
    """Tracks context window usage and decides when to compact.

    The window is not all available to history: every request also carries
    fixed overhead — the system instructions, and the tool schemas — that no
    message accounts for. `reserve()` subtracts it once per run so the
    compaction decisions budget what is actually left (R106); `model_limit`
    keeps meaning the whole window, because persisted usage is measured
    against the window by the provider.

    Usage:
        cm = ContextManager(model_limit=128_000, compact_at=0.80)
        cm.reserve(overhead_tokens)
        stats = cm.usage(history)
        if stats.needs_compaction:
            history = compact(history)
    """

    def __init__(
        self,
        model_limit: int = DEFAULT_MODEL_LIMIT,
        compact_at: float = DEFAULT_COMPACT_AT,
        reserved: int = 0,
        windows: tuple[tuple[str, int], ...] = (),
        answer_floor: int | None = None,
        max_messages: int = MAX_HISTORY_MESSAGES,
    ):
        self.model_limit = model_limit
        self.compact_at = compact_at
        self.reserved = max(0, reserved)
        #: Fewest messages the history may be folded down to when a chat
        #: template's per-message loop is the thing that breaks (R112
        #: follow-up, 2026-12-25). Token budget says nothing about it.
        self.max_messages = max(2, max_messages)
        #: (model name, window) for every model this budget was derived from
        #: (#467). More than one entry means a failover chain, and
        #: `model_limit` is the smallest window in it.
        self.windows = windows
        #: Answer room this model needs, when it is not the flat
        #: `COMPLETION_FLOOR_TOKENS` (R111): a thinking model's own completion
        #: allowance. None keeps the constant, which is the non-thinking case.
        self.answer_floor = answer_floor
        #: Real tokens per estimated token, from the last response's own count
        #: (`calibrate`). 1.0 until a provider has reported one.
        self.token_scale = 1.0
        self._scale_is_assumed = False

    def assume_scale(self) -> None:
        """Plan with the usual correction until a provider has counted.

        The first request of a run has no count to go by, and it is the one a
        switch to a smaller model has to get right.
        """
        self.token_scale = UNMEASURED_TOKEN_SCALE
        self._scale_is_assumed = True

    def calibrate(self, estimated: int, reported: int | None) -> None:
        """Correct the budget with the prompt size the provider counted.

        `CHARS_PER_TOKEN` is an average for prose; code and JSON run denser,
        and message framing is not counted at all. Measured against gemma's
        tokenizer the estimate was 24% low at the median, so a window the
        guard called full at 128,000 really held about 159,000. Only ever
        tightens: an over-estimate wastes some room, an under-estimate
        overruns the window.
        """
        if estimated < MIN_CALIBRATION_TOKENS or not reported:
            return
        self.token_scale = min(MAX_TOKEN_SCALE, max(1.0, reported / estimated))
        self._scale_is_assumed = False

    def room_after(self, history_tokens: int) -> int:
        """Real tokens the window has left once this request is in it."""
        used = (self.reserved + history_tokens) * self.token_scale
        return self.model_limit - int(used)

    @property
    def available(self) -> int:
        """History budget: the window minus fixed per-request overhead.

        Unreserved managers return the full window, so `reserved == 0` is
        exactly the pre-R106 behaviour. A reserve that consumes the whole
        window collapses the budget to 1 token: compaction goes maximally
        aggressive rather than the limit going to zero or negative (either
        of which would silently disable the guard it is meant to serve).

        In estimator units, like everything it is compared with: a window of
        real tokens holds `token_scale` times fewer estimated ones.
        """
        window = int(self.model_limit / self.token_scale)
        if not self.reserved:
            return window
        return max(1, window - self.reserved)

    @property
    def completion_floor(self) -> int:
        """Answer room a request must leave: `COMPLETION_FLOOR_TOKENS`, or
        half the history budget when the window cannot offer that much (#488).

        A floor the window cannot meet refuses every request instead of
        protecting one: a 8,142-token window with 6,942 of per-request overhead
        leaves 1,200 tokens of history room in total, so a flat 1,024-token
        answer floor would allow a 176-token conversation and nothing more.
        Half the budget keeps the protection where it matters — the room a
        request can be asked to leave is always one it could have had.

        R111: a thinking model is given `answer_floor` instead (its own
        advertised completion cap, see `thinking_answer_floor`). The flat
        1,024 was measured against a model that writes text immediately; gemma
        at `reasoning_effort=high` spent 25,100 tokens of thinking and answered
        nothing, so a 1,024-token floor left the guard no lever to pull.
        """
        floor = self.answer_floor or COMPLETION_FLOOR_TOKENS
        return max(
            MIN_COMPLETION_FLOOR_TOKENS,
            min(floor, self.available // 2),
        )

    @property
    def history_target(self) -> int:
        """History size compaction aims for: the budget minus answer room.

        R109 #488. The target used to be `available` itself, so the guard was
        allowed to leave the history at 100% of the budget with no room for a
        reply — measured on run GzZVx45Bflc the room walked 3,487 → 39 while
        the ladder reported `cleared: 0` at every rung. A guard that ends the
        run at the wall is not a valve: the target keeps `completion_floor`
        free for the answer.
        """
        return max(1, self.available - self.completion_floor)

    def reserve(self, overhead_tokens: int) -> int:
        """Charge fixed per-request overhead against the window.

        Called once per run from `PromptAssembler`'s caller, after the
        instructions are final and before the per-request guard is built.
        Returns the resulting history budget.
        """
        self.reserved = max(0, overhead_tokens)
        # A guess may leave spare room, not refuse a run: on a window that is
        # mostly fixed cost it would take the history's whole share.
        if self._scale_is_assumed and self.available < (
                self.model_limit - self.reserved) // 2:
            self.token_scale = 1.0
        return self.available

    @property
    def cannot_fit_any_history(self) -> bool:
        """True when the fixed per-request cost fills the whole window.

        R106 #462: instructions plus tool schemas alone reach `model_limit`,
        so an empty conversation is already `exceed_context_size_error` and
        no compaction can help. Deliberately *not* `compact_at * model_limit`:
        a fixed cost past the trigger still leaves a legal request (the
        measured 33,019 on a 40,960 window left ~7.9k for history) — refusing
        there would break configurations that work. The estimator overcounts
        (measured 1.11x on JSON schemas, 0.97x on prose), so this comparison
        errs towards refusing rather than towards sending the doomed request.
        """
        if not self.reserved:
            return False
        return self.reserved >= self.model_limit

    def estimate_tokens(self, text: str) -> int:
        """~4 chars per token for English/code; non-ASCII runs heavier.

        Non-ASCII characters are counted at NONASCII_CHARS_PER_TOKEN
        (approximation — the provider-reported count still wins wherever
        it is recorded, see HistoryManager.persist_actual_context).
        """
        ascii_chars = sum(1 for c in text if ord(c) < 128)
        nonascii = len(text) - ascii_chars
        return ascii_chars // CHARS_PER_TOKEN + nonascii // NONASCII_CHARS_PER_TOKEN

    def message_tokens(self, message) -> int:
        """Estimated tokens for one message's wire payload.

        Counts what the request actually carries, not just readable text:
        tool-call JSON args (absent content), binary content as a flat
        per-item cost, non-ASCII text heavier than the 4-chars/token
        English approximation.
        """
        total = 0
        for part in getattr(message, "parts", []):
            kind = getattr(part, "part_kind", "")
            if kind == "tool-call":
                args = getattr(part, "args", None)
                if args:
                    total += self.estimate_tokens(str(args))
                continue
            content = getattr(part, "content", None)
            if content is None:
                data = getattr(part, "data", None)  # BinaryContent
                if isinstance(data, (bytes, bytearray)) and len(data):
                    total += IMAGE_TOKENS
                continue
            if isinstance(content, (bytes, bytearray)):
                if len(content):
                    total += IMAGE_TOKENS
                continue
            if hasattr(content, "data") and isinstance(
                getattr(content, "data", None), (bytes, bytearray)
            ):
                # BinaryContent wrapped object: flat cost, never str() it
                # (stringifying megabytes of bytes overcounts ~2000x).
                total += IMAGE_TOKENS
                continue
            total += self.estimate_tokens(str(content))
        return total

    def total_tokens(self, messages) -> int:
        return sum(self.message_tokens(m) for m in messages)

    def usage(self, messages) -> ContextStats:
        total = self.total_tokens(messages)
        # History competes with the reserved overhead for the same window, so
        # the compaction threshold is measured against what is left over.
        budget = self.available
        return ContextStats(
            total_tokens=total,
            model_limit=self.model_limit,
            usage_percent=(total + self.reserved) * self.token_scale
            / self.model_limit
            if self.model_limit
            else 0.0,
            message_count=len(messages),
            # R112 follow-up: a history can be well inside the token budget and
            # still break the provider — a chat template's per-message loop is
            # O(n^2), and gemma's dies past ~500 messages whatever they weigh.
            # Whichever comes first: a large answer room can reach past the
            # threshold, and the request guard refused a run at 73% of a 131k
            # window that trimming would only have touched at 80%.
            needs_compaction=(
                total >= min(budget * self.compact_at,
                             max(self.history_target, budget // 2))
                or len(messages) > self.max_messages
            ),
            reserved_tokens=self.reserved,
        )

    def importance(self, message) -> int:
        """Score a message's retention priority (1–9, higher = keep longer).

        user-prompt: 8 · tool-return with error: 9 · tool-return: 7 · default: 5
        """
        score = 5
        for part in getattr(message, "parts", []):
            kind = getattr(part, "part_kind", "")
            content = str(getattr(part, "content", ""))
            if kind == "user-prompt":
                score = max(score, 8)
            elif kind == "tool-return":
                lower = content.lower()
                if "error" in lower or "fail" in lower:
                    score = max(score, 9)
                elif "exit" in lower:
                    score = max(score, 7)
        return score

    def plan_compaction(self, messages, keep_recent: int = 10) -> tuple[list[int], list[int]]:
        """Partition messages into keep and summarise sets by importance.

        keep: recent + high-importance (score >= 7). summarise: rest.
        """
        n = len(messages)
        recent_start = max(0, n - keep_recent)
        keep, summarise = [], []
        for i, msg in enumerate(messages):
            imp = self.importance(msg)
            if i >= recent_start or imp >= 7:
                keep.append(i)
            else:
                summarise.append(i)
        return keep, summarise


CLEARED_STUB = "[earlier tool result cleared to reclaim context]"
_TRUNCATED_MARK = "…[truncated to reclaim context]"

#: Floor for the per-part truncation cap: an oversized tool return keeps at
#: least this many characters (head+tail). Two callers make two choices on
#: purpose (#466): the per-request guard passes it and gets a *fixed* cap,
#: because there the estimate is trustworthy and a bounded per-part cost is the
#: point; the post-overflow retry passes nothing and gets `_part_cap`'s
#: budget-derived one, because there the estimate is what just failed.
DEFAULT_PART_CHARS = 8000

#: Completion room a request must leave for its answer (#488). Below this the
#: request cannot produce a reply worth sending, so a `max_tokens` clamped to
#: what is left is a doomed request wearing a number the guard chose. Measured
#: 2026-12-23T06:31Z (run GzZVx45Bflc): room walked 3,487 → 39 as the history
#: sat at its mechanical floor, the request went out with `max_tokens: 39`, the
#: model spent it thinking, stopped on `length`, and pydantic-ai raised
#: `Model token limit (39) exceeded`. One home: the guard refuses below this
#: floor and the compaction target leaves it free.
COMPLETION_FLOOR_TOKENS = 1024

#: The least answer room worth protecting when the window cannot afford
#: `COMPLETION_FLOOR_TOKENS` (#488): `ContextManager.completion_floor` floors
#: here, so a tiny window still refuses a request it cannot answer.
MIN_COMPLETION_FLOOR_TOKENS = 128


#: Marker for an oversized part whose middle was dropped (#463). ASCII, so it
#: survives any transport; the two ends are what carry a verdict.
_MIDDLE_MARK = "\n...[middle dropped]...\n"
#: What an old assistant text part is replaced with (#463).
ASSISTANT_STUB = "[earlier assistant text cleared to reclaim context]"
#: What an old thinking part is replaced with (#474). Measured on a live
#: session: thinking was 56,992 of a 103,767-token history and 49,170 of the
#: 74,980 tokens older than the keep window, so it is the only pool large
#: enough to make the guard's budget reachable.
THINKING_STUB = "[earlier thinking cleared to reclaim context]"
#: Share of the window a post-overflow trim aims to leave occupied (#466).
#: The provider refuses a request that leaves nothing to answer in, so a trim
#: that lands exactly at the window would be refused for the next reason.
OVERFLOW_TARGET_FRACTION = 0.7


def head_tail(text: str, limit: int, *, tail_ratio: float = 0.5) -> str:
    """Keep both ends of an oversized text and drop the middle (#463).

    The old slice kept the first `limit` chars, which threw away exactly the
    lines that prove a claim: pytest, mypy and ruff all report at the END of
    their output. `tooloverhead`'s harness band already truncates with
    `TruncationStrategy.head_tail`; this is that policy for our own pass, so
    the two truncators in one run cannot disagree again.

    Public since R107-2: the memory compactor builds its machine-readable
    digest with this same policy — one truncator, one shape.
    """
    if len(text) <= limit:
        return text
    head = int(limit * (1 - tail_ratio))
    # At least one char at each end. `text[-0:]` is the WHOLE string, so a
    # tail_ratio of 0 would otherwise return the input plus the marker —
    # truncation silently disabled by an argument.
    tail = max(1, limit - head)
    return text[:head] + _MIDDLE_MARK + text[-tail:]


def _part_cap(messages, cm: ContextManager, keep_budget: float) -> int:
    """Characters an oversized tool return may keep: what the budget allows.

    #466 measured the cost of a fixed cap. The post-overflow retry had one
    huge tool return on a keep budget of ~82k tokens and a fixed 8,000-char
    cap, so the trimmed history landed at 2,045 tokens — 97% of the room the
    trim was allowed to keep, discarded for nothing. The cap therefore follows
    the budget: whatever is left after every *other* message is split between
    the oversized parts, never below `DEFAULT_PART_CHARS` so a tight history
    keeps the old behaviour.
    """
    oversized = [
        part for msg in messages for part in getattr(msg, 'parts', [])
        if getattr(part, 'part_kind', '') == 'tool-return'
        and isinstance(getattr(part, 'content', None), str)
        and len(part.content) > DEFAULT_PART_CHARS
    ]
    if not oversized:
        return DEFAULT_PART_CHARS
    others = cm.total_tokens(messages) - sum(
        cm.estimate_tokens(part.content) for part in oversized
    )
    room = max(0.0, keep_budget - others)
    return max(DEFAULT_PART_CHARS, int(room * CHARS_PER_TOKEN / len(oversized)))


def mechanical_compact(
    messages,
    cm: ContextManager,
    *,
    keep_budget_fraction: float = 0.5,
    max_part_chars: int | None = None,
    force: bool = False,
    drop_oldest: bool = False,
) -> tuple[list, int]:
    """LLM-free per-request compaction: stub/truncate what the window cannot hold.

    Called when `cm.usage(messages).needs_compaction` before a model
    request (R91 #337). A token-budget walk from the newest message
    backwards keeps messages until their estimated tokens exhaust
    `keep_budget_fraction` of the history budget (the window minus the
    reserved per-request overhead, R106) — a message-count window
    lies, because pydantic-ai merges consecutive user turns in-run and
    tool-return sizes vary wildly (the deepseek-400 shape). Tool-return
    parts past the budget are replaced by `CLEARED_STUB`; any oversized
    tool-return part is truncated to `max_part_chars` — the caller's cap when
    given, else `_part_cap`'s budget-derived one — with a marker
    regardless of age; assistant text older than the budget becomes
    `ASSISTANT_STUB`, and unsigned thinking older than it becomes
    `THINKING_STUB` (#474). Parts are never dropped — tool-call/result pairing
    must survive pydantic-ai's history validation.

    R109 #477 adds the last two rungs of that ladder, because #474's left the
    guard with nothing to reclaim while the history kept growing:

    - An old `user-prompt` that is *itself* oversized is truncated to the same
      cap (head+tail, never stubbed). On the measured session user prompts
      were 86% of the history and the only pool left after thinking was
      reclaimed, so the pass reported a firing every request and reclaimed
      nothing while the request went out over the window. The newest message
      — the turn being served — is never truncated.
    - The keep window is then *escalated* (halved, down to
      `_KEEP_SCALE_FLOOR`) while the history is still over the budget, so a
      protected tail that alone exceeds the budget can still be reached.
      Escalation stops as soon as the history fits — the trigger is a
      tidiness threshold, the budget is the wall.

    R109 #488 changes what "fits" means and adds the rung that was missing.
    The target is `cm.history_target` (the budget minus answer room), not the
    budget itself: a ladder that stops at 100% of the
    budget leaves the request nothing to answer with. And when every part is
    already at its stub, nothing left to reclaim means the history has a
    *floor* above the target — so `drop_oldest` drops the oldest complete turn
    groups, whole, so a tool return can never outlive the call that produced
    it. It is opt-in because the callers that persist their result must not
    lose history: only the per-request guard, whose output is request-scoped,
    may pass it.

    The input list and its messages are not mutated.

    `force` skips the `needs_compaction` gate (#466): after a provider has
    rejected a request the estimate is known to be low, so "it fits" is
    precisely the answer that cannot be trusted.

    Returns (new_messages, cleared_count) — `cleared_count` counts messages
    the pass actually changed, so a firing that reclaimed nothing reports 0.
    Turn groups removed by `drop_oldest` are counted by the caller as
    `len(messages) - len(compacted)`: a removed message is not a rewritten one.
    """
    if not force and not cm.usage(messages).needs_compaction:
        return messages, 0
    target = cm.history_target
    out = messages
    cleared_total = 0
    for scale in _KEEP_SCALE_LADDER:
        keep_budget = cm.available * keep_budget_fraction * scale
        out, cleared = _compact_pass(out, cm, keep_budget, max_part_chars)
        cleared_total += cleared
        if cm.total_tokens(out) <= target:
            break
    if drop_oldest and cm.total_tokens(out) > target:
        out = _drop_oldest_groups(out, cm, target)
    if len(out) > cm.max_messages:
        out, folded = _fold_oldest_groups(
            out, cm.max_messages,
            max_part_chars if max_part_chars is not None else DEFAULT_PART_CHARS,
        )
        cleared_total += folded
    return out, cleared_total


def _turn_starts(messages) -> list[int]:
    """Indices of the messages that open a turn: the ones carrying a prompt.

    A turn group is `[start, next_start)`, so a group holds the prompt and
    everything the agent did in answer to it — including the assistant message
    carrying `ToolCallPart`s and the following `ToolReturnPart`s. That is what
    makes a whole-group drop pairing-safe.
    """
    return [
        i for i, msg in enumerate(messages)
        if any(getattr(part, 'part_kind', '') == 'user-prompt'
               for part in getattr(msg, 'parts', []))
    ]


def _fold_oldest_groups(
    messages, limit: int, cap_chars: int,
) -> tuple[list, int]:
    """Fold whole oldest turn groups into one digest until `limit` messages.

    R112 follow-up: the token ladder stubs and truncates, it never removes
    messages, so a history inside the token budget could still be hundreds of
    messages long — enough to blow a chat template's O(n^2) loop (see
    `MAX_HISTORY_MESSAGES`). One message is worth keeping over none, so the
    removed groups' text becomes a single digest instead of being dropped; the
    newest group is never folded, and groups are taken whole because a tool
    return may not outlive the call that produced it.

    Returns (messages, folded_messages) — folded_messages is 0 when nothing
    had to fold, and counts the messages the digest replaced.
    """
    starts = _turn_starts(messages)
    if len(messages) <= limit or len(starts) < 2:
        return messages, 0
    cut = len(starts) - 1  # keep only the newest turn group at worst
    for k in range(1, len(starts)):
        if 1 + len(messages) - starts[k] <= limit:
            cut = k
            break
    head, tail = messages[: starts[cut]], messages[starts[cut]:]
    lines = [
        content
        for msg in head
        for part in getattr(msg, 'parts', [])
        for content in [getattr(part, 'content', None)]
        if isinstance(content, str) and content
    ]
    digest = head_tail('\n'.join(lines), cap_chars)
    from pydantic_ai.messages import ModelRequest, UserPromptPart

    folded = ModelRequest(parts=[UserPromptPart(
        content='[Earlier turns folded to fit the message '
                f'limit of {limit}]\n{digest}',
    )])
    return [folded] + tail, len(head)


def _drop_oldest_groups(messages, cm: ContextManager, target: int) -> list:
    """Drop whole turn groups from the oldest end until the history fits.

    R109 #488: the ladder can stub every part a history has and still sit
    above the target — measured `cleared: 0` at every rung while room walked
    down to 39 tokens. Stubbing is not removing, so the floor of a long session
    is the sum of its smallest parts; only removing messages moves it.

    The newest group is the turn being served and is never dropped, and a
    history with no prompt at all (nothing to group by) is left alone.
    """
    out = list(messages)
    while cm.total_tokens(out) > target:
        starts = _turn_starts(out)
        if len(starts) < 2:
            break
        out = out[starts[1]:]
    return out


#: Keep-window escalation steps (#477): the pass runs at the caller's fraction
#: first and is retried smaller only while the history is still over the
#: budget. Halving reaches a 3% keep window in four extra passes — bounded, and
#: every extra pass only happens on a history the provider would have rejected.
_KEEP_SCALE_LADDER: tuple[float, ...] = (1.0, 0.5, 0.25, 0.125, 0.0625)


def _compact_pass(
    messages,
    cm: ContextManager,
    keep_budget: float,
    max_part_chars: int | None,
) -> tuple[list, int]:
    """One walk of the history: reclaim what `keep_budget` leaves outside."""
    cap_chars = (
        max_part_chars if max_part_chars is not None
        else _part_cap(messages, cm, keep_budget)
    )
    # Walk newest -> oldest; once the budget is spent, everything older
    # (by index) is eligible for stubbing.
    spent = 0
    budget_start = len(messages)
    for i in range(len(messages) - 1, -1, -1):
        spent += cm.message_tokens(messages[i])
        if spent > keep_budget:
            budget_start = i + 1
            break
    else:
        budget_start = 0
    out: list = []
    cleared = 0
    last = len(messages) - 1
    for i, msg in enumerate(messages):
        new_parts = []
        changed = False
        for part in getattr(msg, "parts", []):
            new_part = _reclaim_part(
                part, i < budget_start, cap_chars, live=(i == last),
            )
            if new_part is not part:
                changed = True
            new_parts.append(new_part)
        if changed:
            cleared += 1
            out.append(_cloned_message(msg, new_parts))
        else:
            out.append(msg)
    return out, cleared


def _reclaim_part(part, outside_window: bool, cap_chars: int,
                  live: bool = False):
    """The part to send instead of `part`, or `part` itself when it stays.

    Returning the SAME object is what makes `cleared` honest (#477): the pass
    runs on every request, and a part that is already its stub is not work.
    `live` marks the newest message — the turn being served.
    """
    kind = getattr(part, "part_kind", "")
    content = getattr(part, "content", None)
    if kind == "text" and isinstance(content, str) and content:
        # #463: assistant narration is the other unbounded region — the walk
        # only ever reclaimed tool returns, so a history whose bulk was model
        # prose overflowed with the guard silent. Older-than-the-window only:
        # the recent messages carry the live turn and keep their text verbatim.
        if outside_window:
            return _replaced_part(part, ASSISTANT_STUB)
        return part
    if kind == "thinking":
        # #474: the guard counted thinking in the budget but had no branch to
        # reclaim it, so on a measured session it cleared 59 parts and
        # reclaimed ~3 tokens a request while 49,170 tokens of old thinking sat
        # untouched. Signed thinking is left alone: Anthropic, Bedrock and
        # Google validate the signature against the text, so rewriting it
        # invalidates the replay.
        if (
            outside_window
            and isinstance(content, str)
            and content
            and not getattr(part, "signature", None)
        ):
            return _replaced_part(part, THINKING_STUB)
        return part
    if kind == "user-prompt":
        # #477: user intent is never stubbed, but an old prompt that is itself
        # oversized is the pool the ladder had no rung for — on the measured
        # session it was everything left after thinking was reclaimed. The
        # live turn is the exception: mangling the request being answered is
        # not a trim, it is a silent misread — that prompt is a refusal
        # (ContextBudgetExhausted), not a truncation.
        if outside_window and not live and isinstance(content, str):
            truncated = _truncate_to_cap(content, cap_chars)
            if truncated is not None:
                return _replaced_part(part, truncated)
        return part
    if kind != "tool-return" or not isinstance(content, str):
        return part
    truncated = _truncate_to_cap(content, cap_chars)
    if truncated is not None:
        return _replaced_part(part, truncated)
    if outside_window:
        return _replaced_part(part, CLEARED_STUB)
    return part


def _truncate_to_cap(content: str, cap_chars: int) -> str | None:
    """`content` head+tail'd to `cap_chars`, or None when it already fits.

    A part that already carries `_TRUNCATED_MARK` is left alone (#477): the
    guard runs on every request, and re-truncating a truncated part erodes it
    a little further each time while reporting work that was never done.
    """
    if len(content) <= cap_chars or content.endswith(_TRUNCATED_MARK):
        return None
    return head_tail(content, cap_chars) + _TRUNCATED_MARK


def _replaced_part(part, text: str):
    """A copy of `part` carrying `text` as its content (type preserved).

    Returns `part` unchanged when it already carries that text (#477): the
    guard runs on every request, and re-stubbing a part that is already its
    stub is what made a no-op pass look like work (`cleared: 384` on a trace
    whose before and after token counts differed by 2).
    """
    if getattr(part, "content", None) == text:
        return part
    clone = copy.copy(part)
    clone.content = text
    return clone


def _cloned_message(msg, parts):
    clone = copy.copy(msg)
    clone.parts = parts
    return clone
