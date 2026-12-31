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
"""R17: write-capable delegation — exec_in_sandbox with diff reporting."""

from helpers import scripted
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)

from codingdude.approvals import ApprovalPolicy

POLICY = ApprovalPolicy(yolo=True)


def _git(workdir, *args):
    import subprocess
    return subprocess.run(['git', *args], cwd=workdir, capture_output=True,
                          text=True)


def _init_repo(workdir):
    _git(workdir, 'init', '-q')
    _git(workdir, '-c', 'user.email=t@t', '-c', 'user.name=t',
         'commit', '-q', '--allow-empty', '-m', 'init')


def delegator(call_args):
    """Model that plays the parent: one delegate call, then a final answer."""
    state = {'called': False}

    def fn(messages: list[ModelMessage], info):
        if not state['called']:
            state['called'] = True
            return ModelResponse(parts=[
                ToolCallPart(tool_name='delegate', args=call_args)])
        returns = [
            str(p.content) for m in messages for p in m.parts
            if isinstance(p, ToolReturnPart)
        ]
        return ModelResponse(parts=[TextPart(content='parent:' + ' | '.join(returns))])

    return scripted(fn)


def sub_script(steps):
    """Scripted subagent: first turn inspects tools or execs, second answers."""
    state = {'n': 0}

    def fn(messages: list[ModelMessage], info):
        state['n'] += 1
        if state['n'] == 1:
            if steps.get('report_tools'):
                names = sorted(
                    t.name for t in
                    (info.model_request_parameters.function_tools or []))
                return ModelResponse(
                    parts=[TextPart(content='TOOLS:' + ','.join(names))])
            return ModelResponse(parts=[
                ToolCallPart(tool_name='exec_in_sandbox',
                             args={'command': steps['command']})])
        returns = [
            str(p.content) for m in messages for p in m.parts
            if isinstance(p, ToolReturnPart)
        ]
        return ModelResponse(parts=[TextPart(content='sub:' + ' | '.join(returns))])

    return scripted(fn)


async def test_default_delegation_has_no_exec_tool(engine, workdir):
    _init_repo(workdir)
    outcome = await engine.run(
        prompt='delegate', workdir=workdir,
        model=delegator({'task': 't'}),
        subagent_model=sub_script({'report_tools': True}),
    )
    assert 'TOOLS:call_graph,find_definition,find_references,glob,grep,impact,list_dir,read_file' in outcome.output


async def test_write_delegation_exposes_exec_tool(engine, workdir):
    _init_repo(workdir)
    outcome = await engine.run(
        prompt='delegate', workdir=workdir,
        model=delegator({'task': 't', 'write': True,
                         'files_in_scope': ['src/a.py']}),
        approvals=POLICY,
        subagent_model=sub_script({'report_tools': True}),
    )
    tools_line = outcome.output.split('TOOLS:')[1].split('\n')[0]
    assert 'exec_in_sandbox' in tools_line
    assert 'edit_file' in tools_line and 'write_file' in tools_line
    for dangerous in (',shell', 'sandbox_promote', 'delegate'):
        assert dangerous not in tools_line


async def test_exec_in_sandbox_runs_in_sandbox_and_reports_diff(engine, workdir):
    _init_repo(workdir)
    outcome = await engine.run(
        prompt='delegate', workdir=workdir,
        model=delegator({'task': 'try a change', 'write': True,
                         'files_in_scope': ['probe.txt']}),
        approvals=POLICY,
        subagent_model=sub_script({'command': 'echo hi > probe.txt'}),
    )
    out = outcome.output
    assert 'sub:exit 0' in out, out
    assert 'Sandbox diff' in out and 'probe.txt' in out
    # the main tree is untouched; the write landed only in the (torn-down)
    # sandbox worktree
    assert not (workdir / 'probe.txt').exists()
    wt = workdir / '.codingdude-worktrees'
    assert not wt.exists() or not any(wt.iterdir())


async def test_write_delegation_without_git_errors_exec(engine, workdir):
    """No git history: no isolated sandbox, so exec must error, not touch main."""
    outcome = await engine.run(
        prompt='delegate', workdir=workdir,
        model=delegator({'task': 't', 'write': True,
                         'files_in_scope': ['src/a.py']}),
        approvals=POLICY,
        subagent_model=sub_script({'command': 'echo pwned > pwned.txt'}),
    )
    assert 'error: no sandbox named' in outcome.output
    assert not (workdir / 'pwned.txt').exists()


async def test_write_delegation_clean_tree_reports_no_diff(engine, workdir):
    _init_repo(workdir)

    def quiet(messages, info):
        return ModelResponse(parts=[TextPart(content='nothing tried')])

    outcome = await engine.run(
        prompt='delegate', workdir=workdir,
        model=delegator({'task': 'look only', 'write': True,
                         'files_in_scope': ['src/a.py']}),
        approvals=POLICY, subagent_model=scripted(quiet),
    )
    # R111 DE-1: the envelope carries "no change" - no diff block, no files
    out = outcome.output
    assert '```diff' not in out
    assert 'files_touched: (none)' in out
    assert 'status: returned' in out


# --- the returned diff is the patch, whatever the child did to git (#483) ----


async def _delegate_then_apply(workdir, commands: list[str], scope: list[str]):
    """One child running `commands`, its return applied by the real tool."""
    import re
    from types import SimpleNamespace

    from pydantic_ai.usage import RunUsage, UsageLimits

    from codingdude.tools import build_delegation_toolset

    left = list(commands)

    def child(messages: list[ModelMessage], info):
        if left:
            return ModelResponse(parts=[ToolCallPart(
                tool_name='exec_in_sandbox', args={'command': left.pop(0)})])
        return ModelResponse(parts=[TextPart(
            content='done\n```delegation-result\n{"claim": "done", "commands": '
                    '[{"command": "mypy", "exit_code": 0, '
                    '"key_output_line": "Success"}]}\n```')])

    tools = build_delegation_toolset(
        workdir, subagent_model=scripted(child), approvals=POLICY).tools
    ctx = SimpleNamespace(usage=RunUsage(), usage_limits=UsageLimits())
    returned = await tools['delegate'].function(
        ctx, 'edit', write=True, files_in_scope=scope,
        acceptance='git --version')
    delegation_id = re.search(r'dlg-[0-9a-f]+', returned).group(0)
    return returned, await tools['apply_delegation'].function(delegation_id)


def _seeded(workdir, content: bytes):
    """A repo where the child's claimed `mypy` success really re-derives.

    `files` names what bare `mypy` checks: with no target the re-run was red
    for want of an argument, and whether mypy could be started at all came from
    the harness's PATH (`uv run` puts its venv there) - so the same change was
    accepted or refused by how the suite was started.
    """
    (workdir / 'a.txt').write_bytes(content)
    (workdir / 'edit.py').write_bytes(
        b"p = open('a.txt', 'rb').read()\n"
        b"open('a.txt', 'wb').write(p.replace(b'one', b'ONE'))\n")
    (workdir / 'a.py').write_bytes(b'x: int = 1\n')
    (workdir / 'pyproject.toml').write_bytes(b'[tool.mypy]\nfiles = ["a.py"]\n')
    _git(workdir, 'init', '-q')
    _git(workdir, 'config', 'user.email', 't@t')
    _git(workdir, 'config', 'user.name', 't')
    _git(workdir, 'add', '-A')
    _git(workdir, 'commit', '-qm', 'init')


async def test_a_diff_ending_in_blank_context_still_applies(workdir):
    """The capture stripped the patch, and a blank context line is a space."""
    _seeded(workdir, b'one\n\n\n\n\nend\n')
    _, verdict = await _delegate_then_apply(
        workdir, ['python edit.py'], ['a.txt'])
    assert 'status: accepted' in verdict, verdict
    assert b'ONE' in (workdir / 'a.txt').read_bytes()


async def test_a_line_ending_warning_does_not_end_up_in_the_patch(workdir):
    """git warns on stderr; the capture glued it to the end of the diff."""
    _git(workdir, 'init', '-q')
    _git(workdir, 'config', 'core.autocrlf', 'true')
    _seeded(workdir, b'one\ntwo\n')
    returned, verdict = await _delegate_then_apply(
        workdir, ['python edit.py',
                  'python -c "open(\'a.txt\',\'wb\').write(b\'ONE\\ntwo\\n\')"'],
        ['a.txt'])
    assert 'warning:' not in returned
    assert 'status: accepted' in verdict, verdict


async def test_work_the_child_staged_or_committed_is_returned(workdir):
    _seeded(workdir, b'one\n')
    returned, verdict = await _delegate_then_apply(
        workdir, ['python edit.py', 'git commit -qam mine',
                  'echo new> b.txt', 'git add b.txt'], ['a.txt', 'b.txt'])
    assert '+ONE' in returned
    assert 'status: accepted' in verdict, verdict
    assert (workdir / 'b.txt').exists()


async def test_bytecode_the_child_left_behind_is_not_part_of_the_change(workdir):
    _seeded(workdir, b'one\n')
    returned, verdict = await _delegate_then_apply(
        workdir, ['python edit.py', 'mkdir __pycache__',
                  'python -c "open(\'__pycache__/x.pyc\',\'wb\').write(bytes(range(9)))"'],
        ['a.txt'])
    assert '__pycache__' not in returned
    assert 'status: accepted' in verdict, verdict


async def test_the_childs_claims_reach_the_verdict(workdir):
    _seeded(workdir, b'one\n')
    _, verdict = await _delegate_then_apply(
        workdir, ['python edit.py'], ['a.txt'])
    assert 'gate: git --version -> exit 0' in verdict
    assert 'mypy: claimed "Success"' in verdict


async def test_a_command_of_several_lines_runs_to_its_last_line(tmp_path):
    """cmd.exe stops at the first newline and reports success: a child's
    `python -c` script did nothing and said `exit 0`, thirty steps in a row."""
    from codingdude.sandbox import exec_in_sandbox_dir
    from codingdude.worktrees import WORKTREE_DIRNAME

    box = tmp_path / WORKTREE_DIRNAME / 'box'
    box.mkdir(parents=True)
    said = await exec_in_sandbox_dir(tmp_path, 'box', (
        'python -c "\n'
        'from pathlib import Path\n'
        "Path('made.txt').write_text('done')\n"
        'print(1 + 1)\n'
        '" && \\\n'
        "echo 'single quoted' last"))
    assert (box / 'made.txt').read_text() == 'done'
    assert said.split()[:2] == ['exit', '0']
    assert '2' in said and 'single quoted last' in said


async def test_a_command_out_of_time_says_what_to_do_instead(tmp_path, monkeypatch):
    """Told only that it timed out, a child ran the same suite four times."""
    from codingdude import sandbox
    from codingdude.worktrees import WORKTREE_DIRNAME

    monkeypatch.setattr(sandbox, 'EXEC_TIMEOUT', 1)
    (tmp_path / WORKTREE_DIRNAME / 'box').mkdir(parents=True)
    said = await sandbox.exec_in_sandbox_dir(tmp_path, 'box', 'sleep 20')
    assert said.startswith('exit -1')
    assert 'timed out after 1s' in said
    assert 'again' in said and 'smaller' in said


async def test_a_subagents_environment_has_what_the_project_locks(
        tmp_path, monkeypatch):
    """`uv run --no-sync pytest` is the project's gate and installs nothing, so
    in an empty environment children installed the tools by hand."""
    import subprocess

    from codingdude import sandbox

    calls = []

    def run(argv, **kwargs):
        calls.append((argv[1:], kwargs.get('cwd')))
        return subprocess.CompletedProcess(argv, 0, '', '')

    monkeypatch.setattr(sandbox.shutil, 'which', lambda name: name)
    monkeypatch.setattr(sandbox.subprocess, 'run', run)

    sandbox.prepare_child_env(tmp_path)
    assert [argv[0] for argv, _ in calls] == ['venv']

    monkeypatch.setattr(sandbox, 'package_store', lambda *a: None)
    calls.clear()
    (tmp_path / 'uv.lock').write_text('', encoding='utf-8')
    sandbox.prepare_child_env(tmp_path)
    assert calls[-1] == (['sync', '--frozen'], tmp_path)


async def test_a_failed_install_does_not_stop_the_subagent(tmp_path, monkeypatch):
    import subprocess

    from codingdude import sandbox

    def run(argv, **kwargs):
        if argv[1] == 'sync':
            raise subprocess.TimeoutExpired(argv, 1)
        return subprocess.CompletedProcess(argv, 0, '', '')

    (tmp_path / 'uv.lock').write_text('', encoding='utf-8')
    monkeypatch.setattr(sandbox.shutil, 'which', lambda name: name)
    monkeypatch.setattr(sandbox.subprocess, 'run', run)
    sandbox.prepare_child_env(tmp_path)


async def test_packages_come_from_a_store_on_the_projects_own_drive(
        workdir, monkeypatch):
    """uv links from a store on the same drive and copies from any other:
    9 s and 390 MB per subagent instead of 1.6 s and 8 MB."""
    from codingdude import sandbox

    _init_repo(workdir)
    drives = {'far': 2}
    monkeypatch.setattr(sandbox, '_drive', lambda p: drives.get(p.name, 1))

    monkeypatch.setattr(sandbox, '_uv_store', lambda uv: workdir / 'near')
    assert sandbox.package_store(workdir, 'uv') is None

    monkeypatch.setattr(sandbox, '_uv_store', lambda uv: workdir / 'far')
    store = sandbox.package_store(workdir, 'uv')
    assert store == (workdir / '.git' / 'codingdude-uv').resolve()

    monkeypatch.setattr(sandbox, '_uv_store', lambda uv: None)
    assert sandbox.package_store(workdir, 'uv') is None
