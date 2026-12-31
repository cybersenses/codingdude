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
"""Language registry (R26): file suffix -> tree-sitter grammar + symbol info.

Tier model:
- Tier 3 (full symbol tools): registered here with function/class node kinds.
- Suffixes without a registry entry degrade gracefully at callers (they must
  handle `spec_for` returning None).

Python is included so callers can branch on capability instead of hardcoding
suffix sets; Python-specific AST work keeps its stdlib-ast path at call sites.
"""

import logging
from dataclasses import dataclass, field
from functools import cache

from tree_sitter import Language

__all__ = [
    'NAV_SUFFIXES', 'PINNED_FULL_SUFFIXES', 'PINNED_NAV_SUFFIXES',
    'LanguageSpec', 'language_for', 'pack_language_name', 'spec_for',
    'supported_languages',
]


@dataclass(frozen=True)
class LanguageSpec:
    """Registry entry: grammar plus the node kinds that define symbols."""

    grammar: Language
    function_nodes: frozenset[str] = field(default_factory=frozenset)
    class_nodes: frozenset[str] = field(default_factory=frozenset)
    name_field: str = 'name'
    # Navigation-only languages (HTML/CSS): no structural editing via
    # edit_symbol, but ids/classes/selectors are navigable symbols.
    navigation_only: bool = False
    symbol_nodes: frozenset[str] = field(default_factory=frozenset)
    # Config languages (JSON/YAML/TOML): navigation symbols are mapping keys,
    # found via each pair node's 'key' field.
    nav_keys: bool = False
    #: Further named definitions, for find_definition and the symbol edits. Not
    #: in `class_nodes`: the dead-code check reports only functions and classes.
    type_nodes: frozenset[str] = frozenset()


_JS_NODES = frozenset({
    'function_declaration', 'generator_function_declaration',
    'function_definition', 'method_definition',
})
_JS_CLASSES = frozenset({'class_declaration', 'class_definition'})
_TS_TYPES = frozenset({
    'abstract_class_declaration', 'interface_declaration',
    'enum_declaration', 'type_alias_declaration',
})


def _js_spec(suffix: str) -> LanguageSpec:
    import tree_sitter_javascript as tsjs

    return LanguageSpec(
        grammar=Language(tsjs.language()),
        function_nodes=_JS_NODES,
        class_nodes=_JS_CLASSES,
    )


def _ts_spec(suffix: str) -> LanguageSpec:
    import tree_sitter_typescript as tsts

    return LanguageSpec(
        grammar=Language(
            tsts.language_tsx() if suffix == '.tsx' else tsts.language_typescript()
        ),
        function_nodes=_JS_NODES,
        class_nodes=_JS_CLASSES,
        type_nodes=_TS_TYPES,
    )


# Odin — grammar ships in the tree-sitter-language-pack (no pinned pip
# package); names are `Name :: ...` declarations, so the first `identifier`
# child is the symbol name (handled by tsedit/cfg fallbacks).
def _odin_spec() -> LanguageSpec:
    from tree_sitter_language_pack import get_language

    return LanguageSpec(
        grammar=get_language('odin'),
        function_nodes=frozenset({'procedure_declaration'}),
        class_nodes=frozenset(
            {'struct_declaration', 'enum_declaration', 'union_declaration'}
        ),
    )


def _python_spec() -> LanguageSpec:
    import tree_sitter_python as tsp

    return LanguageSpec(
        grammar=Language(tsp.language()),
        function_nodes=frozenset({'function_definition'}),
        class_nodes=frozenset({'class_definition'}),
    )


def _c_spec() -> LanguageSpec:
    import tree_sitter_c as tsc

    return LanguageSpec(
        grammar=Language(tsc.language()),
        function_nodes=frozenset({'function_definition'}),
        class_nodes=frozenset(
            {'struct_specifier', 'union_specifier', 'enum_specifier'}
        ),
        type_nodes=frozenset({'type_definition'}),
    )


_CPP_CLASSES = frozenset({'class_specifier', 'struct_specifier'})


def _cpp_spec() -> LanguageSpec:
    import tree_sitter_cpp as tscpp

    return LanguageSpec(
        grammar=Language(tscpp.language()),
        function_nodes=frozenset({'function_definition'}),
        class_nodes=_CPP_CLASSES,
        type_nodes=frozenset({'type_definition'}),
    )


def _csharp_spec() -> LanguageSpec:
    import tree_sitter_c_sharp as tscs

    return LanguageSpec(
        grammar=Language(tscs.language()),
        function_nodes=frozenset(
            {'method_declaration', 'constructor_declaration'}
        ),
        class_nodes=frozenset(
            {
                'class_declaration',
                'interface_declaration',
                'struct_declaration',
                'record_declaration',
            }
        ),
        type_nodes=frozenset({'enum_declaration'}),
    )


def _rust_spec() -> LanguageSpec:
    import tree_sitter_rust as tsr

    return LanguageSpec(
        grammar=Language(tsr.language()),
        function_nodes=frozenset({'function_item'}),
        # impl_item acts as a class container so methods resolve as Type.method.
        class_nodes=frozenset(
            {'struct_item', 'enum_item', 'impl_item', 'trait_item'}
        ),
        type_nodes=frozenset(
            {'type_item', 'const_item', 'static_item', 'macro_definition'}
        ),
    )


def _go_spec() -> LanguageSpec:
    import tree_sitter_go as tsg

    return LanguageSpec(
        grammar=Language(tsg.language()),
        function_nodes=frozenset({'function_declaration', 'method_declaration'}),
        class_nodes=frozenset(),
        type_nodes=frozenset({'type_spec', 'type_alias'}),
    )


def _kotlin_spec() -> LanguageSpec:
    import tree_sitter_kotlin as tsk

    return LanguageSpec(
        grammar=Language(tsk.language()),
        function_nodes=frozenset({'function_declaration'}),
        class_nodes=frozenset(
            {'class_declaration', 'object_declaration'}
        ),
    )


def _java_spec() -> LanguageSpec:
    import tree_sitter_java as tsj

    return LanguageSpec(
        grammar=Language(tsj.language()),
        function_nodes=frozenset(
            {'method_declaration', 'constructor_declaration'}
        ),
        class_nodes=frozenset(
            {
                'class_declaration',
                'interface_declaration',
                'enum_declaration',
                'record_declaration',
            }
        ),
        type_nodes=frozenset({'annotation_type_declaration'}),
    )


def _php_spec() -> LanguageSpec:
    import tree_sitter_php as tsp

    return LanguageSpec(
        grammar=Language(tsp.language_php()),
        function_nodes=frozenset(
            {'function_definition', 'method_declaration'}
        ),
        class_nodes=frozenset(
            {'class_declaration', 'interface_declaration', 'trait_declaration'}
        ),
        type_nodes=frozenset({'enum_declaration'}),
    )


def _bash_spec() -> LanguageSpec:
    import tree_sitter_bash as tsb

    return LanguageSpec(
        grammar=Language(tsb.language()),
        function_nodes=frozenset({'function_definition'}),
        class_nodes=frozenset(),
    )


def _config_spec(module: str) -> LanguageSpec:
    import importlib

    mod = importlib.import_module(module)
    return LanguageSpec(
        grammar=Language(mod.language()),
        navigation_only=True,
        nav_keys=True,
    )


def _html_spec() -> LanguageSpec:
    import tree_sitter_html as tsh

    return LanguageSpec(
        grammar=Language(tsh.language()),
        navigation_only=True,
        # id/class attribute values are the navigable symbols.
        symbol_nodes=frozenset({'attribute_value'}),
    )


def _css_spec() -> LanguageSpec:
    import tree_sitter_css as tsc

    return LanguageSpec(
        grammar=Language(tsc.language()),
        navigation_only=True,
        symbol_nodes=frozenset({'class_name', 'id_name'}),
    )


# R32 #65: suffixes not pinned above resolve via tree-sitter-language-pack.
# Name mapping only where the pack name differs from the bare suffix.
_PACK_NAMES: dict[str, str] = {
    '.rb': 'ruby',
    '.swift': 'swift',
    '.dart': 'dart',
    '.scala': 'scala',
    '.sc': 'scala',
    '.lua': 'lua',
    '.zig': 'zig',
    '.jl': 'julia',
    '.ml': 'ocaml',
    '.mli': 'ocaml',
    '.ex': 'elixir',
    '.exs': 'elixir',
    '.r': 'r',
    '.haskell': 'haskell',
    '.hs': 'haskell',
    '.perl': 'perl',
    '.pl': 'perl',
    '.groovy': 'groovy',
    '.dockerfile': 'dockerfile',
}


def _pack_spec(suffix: str) -> LanguageSpec | None:
    """Fallback spec from tree-sitter-language-pack; navigation-only."""
    from tree_sitter_language_pack import get_language, has_language

    name = _PACK_NAMES.get(suffix, suffix.lstrip('.'))
    if not has_language(name):
        return None
    return LanguageSpec(grammar=get_language(name), navigation_only=True)


@cache
def spec_for(suffix: str) -> LanguageSpec | None:
    """The LanguageSpec for a file suffix, or None if unregistered."""
    suffix = (suffix or '').lower()
    try:
        if suffix in ('.ts', '.tsx'):
            return _ts_spec(suffix)
        if suffix in ('.js', '.jsx', '.mjs'):
            return _js_spec(suffix)
        if suffix == '.odin':
            try:
                return _odin_spec()
            except Exception:  # noqa: BLE001 — grammar missing from the pack
                _PROBE_LOG.warning('pinned odin grammar failed to load; using pack fallback')
        if suffix == '.py':
            return _python_spec()
        if suffix in ('.c', '.h'):
            return _c_spec()
        if suffix in ('.cpp', '.cc', '.cxx', '.hpp', '.hh'):
            return _cpp_spec()
        if suffix == '.cs':
            return _csharp_spec()
        if suffix == '.rs':
            return _rust_spec()
        if suffix == '.go':
            return _go_spec()
        if suffix in ('.kt', '.kts'):
            return _kotlin_spec()
        if suffix in ('.html', '.htm'):
            return _html_spec()
        if suffix == '.css':
            return _css_spec()
        if suffix == '.java':
            return _java_spec()
        if suffix in ('.php', '.phtml'):
            return _php_spec()
        if suffix in ('.sh', '.bash'):
            return _bash_spec()
        if suffix == '.json':
            return _config_spec('tree_sitter_json')
        if suffix in ('.yaml', '.yml'):
            return _config_spec('tree_sitter_yaml')
        if suffix == '.toml':
            return _config_spec('tree_sitter_toml')
    except ImportError:
        pass  # pinned grammar package missing; try the pack below
    return _pack_spec(suffix)


# Suffixes with pinned full-support entries (symbol tools) vs navigation-only
# pinned entries; everything else falls through to the pack.
PINNED_FULL_SUFFIXES = frozenset(
    {
        '.ts', '.tsx', '.js', '.jsx', '.mjs', '.py',
        '.c', '.h', '.cpp', '.cc', '.cxx', '.hpp', '.hh',
        '.cs', '.rs', '.go', '.kt', '.kts', '.java',
        '.php', '.phtml', '.sh', '.bash', '.odin',
    }
)
PINNED_NAV_SUFFIXES = frozenset(
    {'.html', '.htm', '.css', '.json', '.yaml', '.yml', '.toml'}
)

# Suffixes with navigation-only registry support (HTML/CSS tier 2 plus the
# config languages JSON/YAML/TOML).
NAV_SUFFIXES = PINNED_NAV_SUFFIXES


def pack_language_name(suffix: str) -> str | None:
    """tree-sitter-language-pack name for a suffix, or None if unsupported."""
    from tree_sitter_language_pack import (
        detect_language_from_extension,
        has_language,
    )


    name = detect_language_from_extension(suffix.lower().lstrip('.'))
    return name if name and has_language(name) else None


_eager_langs: frozenset[str] | None = None

_PROBE_LOG = logging.getLogger(__name__)


def lazy_languages() -> frozenset[str]:
    """Pack languages that actually load via get_parser (cached — the eager
    available_languages() list is a strict subset; grammars load lazily)."""
    global _eager_langs
    if _eager_langs is None:
        from tree_sitter_language_pack import (
            available_languages,
            get_parser,
            manifest_languages,
        )

        lazy_ok = set()
        for name in sorted(set(manifest_languages()) - set(available_languages())):
            try:
                get_parser(name)
                lazy_ok.add(name)
            except Exception as exc:  # pragma: no cover - defensive probe
                _PROBE_LOG.warning('grammar %s failed to load: %s', name, exc)
        _eager_langs = frozenset(available_languages()) | lazy_ok
    return _eager_langs


def supported_languages() -> dict[str, object]:
    """Capability summary: full-support pinned suffixes, navigation-only
    pinned suffixes, and the pack's language names (locally loadable)."""
    from tree_sitter_language_pack import manifest_languages

    return {
        'full': sorted(PINNED_FULL_SUFFIXES),
        'navigation_only': sorted(PINNED_NAV_SUFFIXES),
        'pack_languages': sorted(lazy_languages()),
        'pack_manifest_total': len(manifest_languages()),
    }


def language_for(suffix: str) -> Language:
    """Backward-compatible grammar lookup (jslang migration path)."""
    spec = spec_for(suffix)
    if spec is None:
        raise ValueError(f'No grammar registered for suffix {suffix!r}')
    return spec.grammar
