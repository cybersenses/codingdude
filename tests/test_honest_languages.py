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
"""The language tools say what they can and cannot do."""

from codingdude.ast_tools import build_ast_toolset
from codingdude.refactor import build_refactor_toolset


def test_the_list_separates_what_works_from_what_is_only_parsed(tmp_path):
    text = build_ast_toolset(tmp_path).tools['list_languages'].function()
    lines = text.splitlines()
    full = next(line for line in lines if line.startswith('Full support'))
    for name in ('.py', '.go', '.php', '.odin'):
        assert name in full
    assert 'swift' not in full.lower()
    assert 'no definitions' in text, 'the other languages are parsed, no more'
    assert len(text) < 1_500, 'not a list of 378 names'


async def test_a_rename_names_the_files_it_could_not_change(tmp_path):
    (tmp_path / 'a.py').write_text('def greet():\n    pass\n')
    (tmp_path / 'b.go').write_text('package b\nfunc greet() {}\n')
    (tmp_path / 'c.go').write_text('package c\n')
    text = await build_refactor_toolset(tmp_path).tools['rename_symbol'].function('greet', 'hello')
    assert 'hello' in (tmp_path / 'a.py').read_text()
    assert 'greet' in (tmp_path / 'b.go').read_text()
    assert 'b.go' in text and 'c.go' not in text
