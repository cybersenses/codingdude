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
"""Did an edit break the syntax of a file? Asked of the language's own parser."""

from pathlib import Path

from tree_sitter import Node, Parser

from .langs import spec_for

#: Their parsers accept anything or call ordinary pages broken.
_NOT_CODE = frozenset({'.html', '.htm', '.css'})


def _first_error(node: Node) -> Node | None:
    """The first unreadable or missing piece at or below `node`."""
    while node.has_error and not (node.is_error or node.is_missing):
        broken = next((c for c in node.children if c.has_error or c.is_missing), None)
        if broken is None:
            break
        node = broken
    return node if node.has_error or node.is_missing else None


def broken_syntax(path: str, before: str, after: str) -> str:
    """One sentence when `after` no longer parses and `before` did, else ''.

    `before` is empty for a new file. Languages without a full parser are not
    judged, and neither is a file that was broken already.
    """
    suffix = Path(path).suffix.lower()
    spec = None if suffix in _NOT_CODE else spec_for(suffix)
    if spec is None:
        return ''
    parser = Parser(spec.grammar)
    error = _first_error(parser.parse(after.encode()).root_node)
    if error is None or parser.parse(before.encode()).root_node.has_error:
        return ''
    return (f'warning: {path} has a syntax error since this edit, first seen at '
            f'line {error.start_point[0] + 1}. The file was written; repair it.')
