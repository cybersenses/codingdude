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
"""find_references lists the uses of a name, once each, and not its definition."""

import re

import pytest

from codingdude.ast_tools import build_ast_toolset

#: Per language: a file in which `greet` is defined on one line and used on another.
FILES = {
    'a.php': ('<?php\nfunction greet($n) { return 2; }\n$x = greet(1);\n', [3]),
    'a.sh': ('greet() { return 2; }\ngreet 1\n', [2]),
    'a.odin': ('package a\ngreet :: proc() -> int { return 2 }\nb :: proc() -> int { return greet() }\n', [3]),
    'a.c': ('int greet(int n) { return n; }\nint b(void) { return greet(1); }\n', [2]),
    'a.cpp': ('int greet(int n) { return n; }\nint b() { return greet(1); }\n', [2]),
    'a.py': ('def greet():\n    pass\n\n\ngreet()\n', [5]),
    'a.js': ('function greet() {}\ngreet();\n', [2]),
    'a.go': ('package a\nfunc greet() {}\nfunc b() { greet() }\n', [3]),
    'a.rs': ('fn greet() {}\nfn b() { greet(); }\n', [2]),
    'A.java': ('class A { void greet() {}\nvoid b() { greet(); } }\n', [2]),
    'a.cs': ('class A { void greet() {}\nvoid b() { greet(); } }\n', [2]),
    'a.kt': ('fun greet() {}\nfun b() { greet() }\n', [2]),
}


@pytest.mark.parametrize('whole_folder', [True, False])
@pytest.mark.parametrize('name', FILES)
def test_uses_once_each_without_the_definition(tmp_path, name, whole_folder):
    text, lines = FILES[name]
    (tmp_path / name).write_text(text, encoding='utf-8')
    find = build_ast_toolset(tmp_path).tools['find_references'].function
    found = find('greet', '.' if whole_folder else name)
    assert [int(n) for n in re.findall(re.escape(name) + r':(\d+)', found)] == lines, found
