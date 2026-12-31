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
"""Does the project still load after a change? (R111)

Seen on ticket 374: four edits did what the ticket said and left a fifth file
importing a name that was gone. Two of four models reported it as done.
"""

import subprocess

import pytest

from codingdude.load_check import import_problems, listed, new_problems


@pytest.fixture
def project(tmp_path):
    """`write(**files)` puts files in a git project; `/` is spelled `__of__`."""
    subprocess.run(['git', 'init', '-q'], cwd=tmp_path, check=True)

    def write(files: dict[str, str]):
        for name, text in files.items():
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding='utf-8')
        return tmp_path

    return write


BASE = {
    'src/pkg/__init__.py': '',
    'src/pkg/tools.py': "SKIP = {'x'}\n",
    'src/pkg/walk.py': 'from .tools import SKIP\n',
    'src/pkg/user.py': 'from .walk import SKIP\n\nprint(SKIP)\n',
}


def test_a_name_that_went_away_is_found_in_the_file_nobody_touched(project):
    root = project(BASE)
    before = import_problems(root)
    assert before == frozenset()
    project({'src/pkg/tools.py': 'def skip(name): return False\n',
             'src/pkg/walk.py': 'from .tools import skip\n'})
    assert new_problems(before, import_problems(root)) == [
        'src/pkg/user.py: imports `SKIP` from `.walk`, which has no such name']


@pytest.mark.parametrize('line, why', [
    ('from pkg.tools import GONE', 'imports `GONE` from `pkg.tools`'),
    ('from pkg.gone import x', 'imports from `pkg.gone`'),
    ('from .gone import x', 'imports from `.gone`'),
    ('from . import gone', 'imports `gone` from `.`'),
    ('import pkg.gone', 'imports `pkg.gone`'),
    ('def f():\n    from .tools import GONE', 'imports `GONE`'),
    ('def f(:', 'does not parse, line 1'),
])
def test_what_cannot_load(project, line, why):
    problems = import_problems(project({**BASE, 'src/pkg/new.py': line + '\n'}))
    assert len(problems) == 1
    assert next(iter(problems)).startswith('src/pkg/new.py: ' + why)


@pytest.mark.parametrize('line', [
    'import os.path, json',
    'from somewhere.else_ import thing',
    'from . import tools',
    'from .tools import *',
    'from .tools import SKIP as S, __name__ as n',
    'import pkg.tools as t',
    'try:\n    from .gone import x\nexcept ImportError:\n    x = None',
    'try:\n    from .tools import GONE\nexcept (AttributeError, ImportError):\n    pass',
])
def test_what_is_not_a_problem(project, line):
    assert import_problems(project({**BASE, 'src/pkg/new.py': line + '\n'})) == frozenset()


@pytest.mark.parametrize('binds', [
    'if True:\n    X = 1\nelse:\n    pass',
    'try:\n    import json as X\nexcept ImportError:\n    X = None',
    'for X in range(3): pass',
    'with open("f") as X: pass',
    'X: int = 1',
    'A, (B, *X) = 1, (2, 3)',
    'class X: pass',
    'async def X(): pass',
    'def f():\n    global X\n    X = 1',
    'def __getattr__(name): return 1',
    'globals().update(X=1)',
    'from os import *',
    'match 1:\n    case X: pass',
    'type X = int',
])
def test_every_way_a_module_can_have_a_name(project, binds):
    root = project({**BASE, 'src/pkg/has.py': binds + '\n',
                    'src/pkg/new.py': 'from .has import X\n'})
    assert import_problems(root) == frozenset()


def test_a_script_is_read_and_never_run(project):
    root = project({**BASE, 'boom.py': 'open("ran", "w")\nraise SystemExit(3)\n'})
    assert import_problems(root) == frozenset()
    assert not (root / 'ran').exists()


def test_ignored_files_are_not_the_projects(project):
    root = project({**BASE, '.gitignore': 'old/\n', 'old/bad.py': 'def (\n'})
    assert import_problems(root) == frozenset()


def test_without_git_nobody_can_say(tmp_path):
    assert import_problems(tmp_path / 'gone') is None
    assert new_problems(None, frozenset({'a'})) == []
    assert new_problems(frozenset(), None) == []


def test_what_was_already_broken_is_not_blamed(project):
    root = project({**BASE, 'src/pkg/old.py': 'from .gone import x\n'})
    before = import_problems(root)
    assert len(before) == 1
    project({'src/pkg/other.py': 'Y = 1\n'})
    assert new_problems(before, import_problems(root)) == []


def test_a_long_list_is_cut():
    text = listed([f'p{i}' for i in range(13)])
    assert text.count('\n') == 10 and text.endswith('- and 3 more')


# --- the end of a run --------------------------------------------------------


def renames(*answers):
    """A model that renames `SKIP` and then does what `answers` say, one step for
    each automatic check it is sent: an edit, or text."""
    from helpers import scripted
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

    asked = []

    def write(n, path, old, new):
        return ModelResponse(parts=[ToolCallPart(
            'edit_file', {'path': path, 'old_text': old, 'new_text': new},
            tool_call_id=f'c{n}')])

    def fn(messages, info):
        checks = [str(p.content) for m in messages for p in m.parts
                  if 'automatic check' in str(getattr(p, 'content', ''))]
        done = sum(1 for m in messages for p in m.parts
                   if type(p).__name__ == 'ToolReturnPart' and p.tool_name == 'edit_file')
        asked[:] = checks
        if done == 0:
            return write(0, 'src/pkg/tools.py', "SKIP = {'x'}", 'def skip(name): return False')
        step = answers[len(checks) - 1] if checks else None
        if isinstance(step, Exception):
            raise step
        if isinstance(step, tuple) and done < 1 + len(checks):
            return write(done, *step)
        return ModelResponse(parts=[TextPart(
            content='all repaired' if checks else 'renamed it')])

    return scripted(fn), asked


async def finish(db, home, root, model):
    from codingdude.approvals import ApprovalPolicy
    from codingdude.config import load_config
    from codingdude.engine import Engine

    subprocess.run('git add -A && git -c user.email=t@t -c user.name=t commit -qm x',
                   cwd=root, shell=True, check=True)
    events = []
    engine = Engine(config=load_config(), db=db)
    outcome = await engine.run(
        prompt='rename SKIP', workdir=root, model=model, emit=events.append,
        approvals=ApprovalPolicy(yolo=True))
    await engine.drain_post_run()
    return outcome, [e for e in events if e['type'] == 'LOAD_CHECK'], events


SMALL = {k: v for k, v in BASE.items() if 'user' not in k}


async def test_the_agent_repairs_what_it_broke_before_it_is_done(project, db, home):
    root = project(SMALL)
    model, asked = renames(('src/pkg/walk.py', 'SKIP', 'skip'))
    outcome, checks, events = await finish(db, home, root, model)
    assert outcome.output == 'all repaired' and outcome.load_problems == ()
    assert len(asked) == 1 and 'src/pkg/walk.py: imports `SKIP`' in asked[0]
    assert [c['ok'] for c in checks] == [False, True]
    assert len([e for e in events if e['type'] == 'RUN_USAGE']) == 1


async def test_it_is_asked_once_more_only_when_it_got_further(project, db, home):
    root = project(SMALL)
    model, asked = renames('fine as it is', 'never reached')
    outcome, checks, _ = await finish(db, home, root, model)
    assert len(asked) == 1
    assert len(outcome.load_problems) == 1
    root = project({**SMALL, 'src/pkg/tools.py': "SKIP = {'x'}\n"})
    model, asked = renames(('src/pkg/walk.py', 'SKIP', 'skipp'),
                           ('src/pkg/walk.py', 'skipp', 'skip'))
    outcome, checks, _ = await finish(db, home, root, model)
    assert outcome.load_problems == () and len(asked) == 2


async def test_a_repair_that_dies_keeps_the_answer_and_says_what_is_broken(
        project, db, home):
    model, _ = renames(RuntimeError('the model went away'))
    outcome, checks, _ = await finish(db, home, project(SMALL), model)
    assert outcome.output == 'renamed it' and outcome.status == 'complete'
    assert len(outcome.load_problems) == 1
    assert 'went away' in checks[-1]['repair_failed']


async def test_a_run_that_breaks_nothing_hears_nothing(project, db, home):
    from helpers import say, scripted

    outcome, checks, _ = await finish(db, home, project(SMALL), scripted(say('hello')))
    assert outcome.output == 'hello' and checks == [] and outcome.load_problems == ()
