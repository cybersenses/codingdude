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
"""A fan-out over a real repo, for the tests that need one (R111 DE-7..DE-9).

A real plan, real child agents in real worktrees, real patches and a real gate
process. Only the children's *model* is scripted: it runs the command its task
names.
"""

import inspect
import re
import subprocess  # nosec B404 - test fixture spawns git only, argv list
import sys
from pathlib import Path
from types import SimpleNamespace

from helpers import scripted
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.usage import RunUsage, UsageLimits

from codingdude.approvals import ApprovalPolicy
from codingdude.config import DelegationConfig
from codingdude.delegation import DelegatedSpend
from codingdude.tools import build_delegation_toolset

PY = Path(sys.executable).as_posix()
GATE = f'{PY} -B check.py'
PAD = '# padding, so that reading the file costs something\n' * 200


def git(workdir: Path, *args: str) -> str:
    return subprocess.run(  # nosec B603 B607 - fixed argv, no shell
        ['git', *args], cwd=workdir, capture_output=True, text=True, check=True,
    ).stdout


def make_repo(tmp_path: Path) -> Path:
    """Three disjoint modules behind a gate that hates 99."""
    workdir = tmp_path / 'repo'
    (workdir / 'src').mkdir(parents=True)

    def write(rel, text):
        (workdir / rel).write_text(text, encoding='utf-8', newline='\n')

    for name in ('alpha', 'beta', 'gamma'):
        write(f'src/{name}.py', PAD + f'{name.upper()} = 1\n')
    write('edit.py',
          'import sys\n'
          'path, value = sys.argv[1:]\n'
          'text = open(path, newline="").read()\n'
          'open(path, "w", newline="").write(text.replace("= 1", "= " + value))\n')
    # Red as soon as any module says 99, and each run leaves a mark.
    write('check.py',
          'import pathlib\n'
          'bad = [p.name for p in sorted(pathlib.Path("src").glob("*.py"))\n'
          '       if p.read_text().rstrip().endswith("= 99")]\n'
          'open("../gate.log", "a").write("run\\n")\n'
          'print("3 failed: " + ", ".join(bad) if bad else "12 passed")\n'
          'raise SystemExit(1 if bad else 0)\n')
    write('.codingdude.toml', f"[fleet]\ngate = '{GATE}'\n")
    git(workdir, 'init', '-q')
    git(workdir, 'config', 'core.autocrlf', 'false')
    git(workdir, 'config', 'user.email', 't@t')
    git(workdir, 'config', 'user.name', 't')
    git(workdir, 'add', '-A')
    git(workdir, 'commit', '-qm', 'init')
    return workdir


def child_model():
    """Runs the `RUN: <command>` its task names, then reports `CLAIM: <text>`."""
    def fn(messages, info):
        prompt = str(messages[0].parts[-1].content)
        if 'EXPLODE' in prompt:
            raise RuntimeError('the model endpoint went away')
        returned = [p for m in messages for p in m.parts
                    if isinstance(p, ToolReturnPart)]
        commands = re.findall(r'RUN: (.+)', prompt)
        if len(returned) < len(commands):
            return ModelResponse(parts=[ToolCallPart(
                tool_name='exec_in_sandbox',
                args={'command': commands[len(returned)]})])
        said = '; '.join(str(p.content) for p in returned)
        return ModelResponse(parts=[TextPart(
            content=f'{said}\n```delegation-result\n'
                    f'{{"claim": "{re.search("DO (.+)", prompt).group(1)}"}}\n```')])

    return scripted(fn)


def streamed(respond):
    """A stream function saying what `respond` returns, async or not. A child always
    streams, so its loop can be seen while it is still writing."""
    from pydantic_ai.exceptions import OutputTokenLimitExceeded
    from pydantic_ai.messages import ThinkingPart
    from pydantic_ai.models.function import DeltaThinkingPart, DeltaToolCall

    async def stream(messages, info):
        response = respond(messages, info)
        if inspect.isawaitable(response):
            response = await response
        for i, part in enumerate(response.parts):
            if isinstance(part, ToolCallPart):
                yield {i: DeltaToolCall(name=part.tool_name,
                                        json_args=part.args_as_json_str())}
            elif isinstance(part, ThinkingPart):
                yield {i: DeltaThinkingPart(content=part.content)}
            else:
                yield part.content
        if response.finish_reason == 'length':
            raise OutputTokenLimitExceeded('Model token limit exceeded')

    return stream


def set_to(name: str, value: int) -> str:
    return (f'DO set {name} to {value}\n'
            f'RUN: {PY} edit.py src/{name}.py {value}')


class Fleet:
    """The production toolset over `repo`, with what it emitted and spent."""

    def __init__(self, workdir: Path, policy=None, limits=None, grader=None,
                 db=None, session: str = '', model=None, thinking=None, **cfg):
        self.workdir = workdir
        self.session = session
        self.events: list[dict] = []
        self.spend = DelegatedSpend()
        self.ctx = SimpleNamespace(
            usage=RunUsage(), usage_limits=limits or UsageLimits(request_limit=None))
        self.tools = build_delegation_toolset(
            workdir, model or child_model(), thinking=thinking,
            approvals=policy or ApprovalPolicy(yolo=True),
            emitter=self.events.append, spend_ledger=self.spend, grader=grader,
            db=db, session_id=session,
            delegation_config=DelegationConfig(**cfg),
        ).tools

    async def plan(self, *names: str) -> str:
        text = await self.tools['plan_fanout'].function(
            'change the constants', [f'src/{n}.py' for n in names])
        return re.search(r'plan-\d+', text).group(0)

    async def run(self, plan_id: str, tasks: list[str], **kw) -> str:
        return await self.tools['delegate_many'].function(
            self.ctx, plan_id, tasks, **kw)

    def value(self, name: str) -> str:
        return (self.workdir / 'src' / f'{name}.py').read_text().split()[-1]

    def of(self, kind: str) -> list[dict]:
        return [e for e in self.events if e['type'] == kind]
