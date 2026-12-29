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
"""An edit that breaks a file's syntax says so, in every language with full support."""

import pytest

from codingdude.approvals import ApprovalPolicy
from codingdude.syntax_check import broken_syntax
from codingdude.tools import build_toolset

GOOD = {
    'a.py': 'def f():\n    return 1\n',
    'a.js': 'function f() {\n  return 1;\n}\n',
    'a.ts': 'function f(): number {\n  return 1;\n}\n',
    'a.tsx': 'const f = () => <b>x</b>;\nfunction g() {\n  return 1;\n}\n',
    'a.c': 'int f(void) {\n  return 1;\n}\n',
    'a.cpp': 'int f() {\n  return 1;\n}\n',
    'a.cs': 'class A {\n  int F() { return 1; }\n}\n',
    'a.rs': 'fn f() -> i32 {\n  return 1;\n}\n',
    'a.go': 'package a\nfunc f() int {\n  return 1\n}\n',
    'a.kt': 'fun f(): Int {\n  return 1\n}\n',
    'A.java': 'class A {\n  int f() { return 1; }\n}\n',
    'a.php': '<?php\nfunction f() {\n  return 1;\n}\n',
    'a.sh': 'f() {\n  return 1\n}\n',
    'a.odin': 'package a\nf :: proc() -> int {\n  return 1\n}\n',
    'a.json': '{\n  "return": 1\n}\n',
}


@pytest.mark.parametrize('name', GOOD)
def test_a_file_that_breaks_is_named_with_its_line(name):
    good = GOOD[name]
    bad = good.replace('1', '((', 1)
    assert broken_syntax(name, good, good + '\n') == ''
    text = broken_syntax(name, good, bad)
    assert 'syntax' in text and name in text and 'line ' in text


def test_a_file_that_was_already_broken_or_is_no_code_is_left_alone():
    bad = 'function f( {\n'
    assert broken_syntax('a.js', bad, bad + '\n') == ''
    assert broken_syntax('a.md', 'x', '((((') == ''


@pytest.mark.parametrize('tool', ['edit_file', 'edit_symbol', 'write_file'])
def test_the_edit_tools_pass_the_warning_on_and_still_write(tmp_path, tool):
    target = tmp_path / 'a.go'
    tools = build_toolset(tmp_path, approvals=ApprovalPolicy(yolo=True)).tools
    if tool == 'edit_file':
        target.write_text(GOOD['a.go'], encoding='utf-8', newline='\n')
        tools['read_file'].function('a.go')
        result = tools[tool].function('a.go', 'return 1', 'return ((')
    elif tool == 'edit_symbol':
        target.write_text(GOOD['a.go'], encoding='utf-8', newline='\n')
        tools['read_file'].function('a.go')
        result = tools[tool].function('a.go', 'f', 'func f() int {\n  return ((\n}')
    else:
        result = tools[tool].function('a.go', GOOD['a.go'].replace('1', '(('))
    assert 'syntax' in result and 'line 3' in result
    assert '((' in target.read_text(encoding='utf-8')
