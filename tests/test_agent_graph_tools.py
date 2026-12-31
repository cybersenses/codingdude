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
"""Agents and subagents can ask for the call graph of a file and the impact of a change."""

import pytest
from pydantic_ai import ModelRetry

from codingdude.ast_tools import build_ast_toolset


@pytest.fixture
def tools(tmp_path):
    (tmp_path / 'low.py').write_text('def add(a, b):\n    return a + b\n\n\ndef twice(a):\n    return add(a, a)\n')
    (tmp_path / 'high.py').write_text('from low import twice\n\nprint(twice(2))\n')
    (tmp_path / 'notes.txt').write_text('nothing\n')
    return build_ast_toolset(tmp_path).tools


def test_the_call_graph_names_who_calls_whom(tools):
    text = tools['call_graph'].function('low.py')
    assert 'twice -> add' in text


def test_a_file_without_a_call_graph_is_refused_with_the_reason(tools):
    with pytest.raises(ModelRetry, match='notes.txt'):
        tools['call_graph'].function('notes.txt')
    with pytest.raises(ModelRetry):
        tools['call_graph'].function('missing.py')
    with pytest.raises(ModelRetry):
        tools['call_graph'].function('../outside.py')


def test_the_impact_names_the_files_that_use_a_changed_file(tools):
    text = tools['impact'].function(['low.py'])
    assert 'low.py' in text and 'high.py' in text
    assert 'high.py' not in tools['impact'].function(['notes.txt'])


def test_subagents_get_both(tmp_path):
    import inspect

    from codingdude import ast_tools

    source = inspect.getsource(ast_tools.navigation)
    assert "'call_graph'" in source and "'impact'" in source
