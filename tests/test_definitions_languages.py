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
"""find_definition finds what each language really defines, nested or not."""

import pytest

from codingdude.langs import spec_for
from codingdude.tsedit import ts_symbol_spans

CASES = {
    'go': ('.go', 'package a\ntype Shape struct { w int }\ntype Mover interface { Move() }\ntype ID = string\nfunc f() {}\n',
           ['Shape', 'Mover', 'ID', 'f']),
    'csharp': ('.cs', 'namespace N {\n  class S { int Area() { return 1; } }\n  enum E { A }\n  namespace M { interface I { } }\n}\n',
               ['S', 'S.Area', 'E', 'I']),
    'cpp': ('.cpp', 'namespace n {\nclass S { int a() { return 1; } };\nint f() { return 1; }\n}\n'
                    'int S::m() { return 1; }\ntemplate<class T> T g(T x) { return x; }\n#ifdef X\nint h() { return 1; }\n#endif\n',
            ['S', 'S.a', 'f', 'S::m', 'g', 'h']),
    'c': ('.c', 'typedef struct { int a; } Point;\n#ifdef X\nint g(void) { return 1; }\n#endif\n', ['Point', 'g']),
    'ts': ('.ts', 'export const f = (a: number) => a;\nconst g = function () {};\ninterface I { a: number }\n'
                  'type T = number;\nenum E { A }\nexport abstract class A { m() {} }\nnamespace N { export function k() {} }\n',
           ['f', 'g', 'I', 'T', 'E', 'A', 'A.m', 'k']),
    'js': ('.js', 'const f = () => 1;\nexport const g = async () => 1;\nfunction* gen() {}\n', ['f', 'g', 'gen']),
    'kotlin': ('.kt', 'object O {\n  fun a() {}\n}\ninterface I {\n  fun b()\n}\n', ['O', 'O.a', 'I']),
    'rust': ('.rs', 'mod m { fn inner() {} }\ntype T = i32;\nconst X: i32 = 1;\nmacro_rules! mac { () => {} }\n', ['inner', 'T', 'X', 'mac']),
    'php': ('.php', '<?php\nnamespace N;\nenum E { case A; }\ninterface I {}\ntrait T { function t() {} }\n', ['E', 'I', 'T', 'T.t']),
    'java': ('.java', 'class S {\n  class In { void z() {} }\n}\nrecord R(int a) {}\n@interface Note {}\n', ['S', 'S.In', 'R', 'Note']),
    'bash': ('.sh', 'function a { echo; }\nif true; then\n  b() { :; }\nfi\n', ['a', 'b']),
}


@pytest.mark.parametrize('case', CASES)
def test_every_definition_is_found_with_its_own_text(case):
    suffix, text, names = CASES[case]
    source = text.encode()
    spans = ts_symbol_spans(source, spec_for(suffix))
    assert set(names) <= set(spans), sorted(spans)
    for name in names:
        start, end = spans[name]
        assert name.split('.')[-1].split('::')[-1].encode() in source[start:end]


def test_a_local_value_is_not_a_definition():
    source = b'const n = 1;\nlet s = "x";\nfunction f() { const inner = () => 1; }\n'
    assert set(ts_symbol_spans(source, spec_for('.js'))) == {'f'}
