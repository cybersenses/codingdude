# CodingDude - a personal coding agent.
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
"""Measure a fan-out against doing the same ticket serially (R111 DE-10, #487).

    uv run python tools/fanout_probe.py --repo COPY --files a.py b.py \\
        --task ticket.md --model PROVIDER:MODEL --base-url URL --out result.json

Runs the ticket twice through the production engine, on `--repo` reset to its
HEAD before each arm: once told to use `plan_fanout` and `delegate_many`, once
told to do the work itself. Both arms get the same ticket, model and config, in
a config home of their own. Point it at a throwaway clone: `--repo` is reset
with `git reset --hard` and must hold nothing worth keeping.

The number that answers PRD Q1 is `generalist`: the size of each request the
main agent sent, so its window before and after the consolidation came back.
"""

import argparse
import asyncio
import json
import os
import subprocess  # nosec B404 - git only, argv lists
import tempfile
import time
from pathlib import Path

FLEET = (
    '{task}\n\nDo this as a fan-out. Call `plan_fanout` with exactly these files: '
    '{files}. Then call `delegate_many` once with the plan_id it gives you and one '
    'task per unit; each task must say what to change in that file and why, '
    'because the sub-agent sees nothing else. Do not edit the files yourself. '
    'When it returns, report the result in a few sentences.')
SERIAL = (
    '{task}\n\nDo this yourself, one file at a time, in these files only: {files}. '
    'Do not delegate. When all of them are changed run `{gate}` and report the '
    'result in a few sentences.')


def git(repo: Path, *args: str) -> str:
    return subprocess.run(  # nosec B603 B607
        ['git', *args], cwd=repo, capture_output=True, text=True, check=True,
        encoding='utf-8').stdout


def reset(repo: Path) -> None:
    git(repo, 'reset', '--hard', '-q')
    git(repo, 'clean', '-fdq')


def main_requests(db, session: str) -> list[dict]:
    """Every request the main agent made: its size and the tools it then called."""
    out = []
    for payload in db.load_messages(session):
        batch = json.loads(payload)
        for message in batch if isinstance(batch, list) else [batch]:
            if message.get('kind') == 'response':
                usage = message.get('usage') or {}
                out.append({
                    'input': usage.get('input_tokens', 0),
                    'output': usage.get('output_tokens', 0),
                    'calls': [p['tool_name'] for p in message['parts']
                              if p.get('part_kind') == 'tool-call']})
    return out


def spans(events: list[dict], start: str, end: str, key: str) -> dict[str, float]:
    began = {e[key]: e['at'] for e in events if e['type'] == start}
    return {e[key]: round(e['at'] - began[e[key]], 1)
            for e in events if e['type'] == end and e[key] in began}


async def arm(name: str, prompt: str, repo: Path, db, limit: float) -> dict:
    from codingdude import sandbox
    from codingdude.approvals import ApprovalPolicy
    from codingdude.config import load_config
    from codingdude.context import prime_context_lengths
    from codingdude.engine import Engine

    reset(repo)
    config = load_config()
    # As the worker does at boot: the model's window, answer cap and thinking modes.
    await asyncio.to_thread(prime_context_lengths, config.models, config.providers)
    events: list[dict] = []
    venvs: list[float] = []
    make_venv = sandbox._make_venv

    def timed_venv(path: Path):
        began = time.perf_counter()
        try:
            return make_venv(path)
        finally:
            venvs.append(round(time.perf_counter() - began, 1))

    session = db.create_session(repo, title=f'fanout probe: {name}')
    sandbox._make_venv = timed_venv
    began, error, output = time.perf_counter(), None, ''
    try:
        outcome = await asyncio.wait_for(Engine(config=config, db=db).run(
            prompt=prompt, workdir=repo, session_id=session, telemetry=False,
            approvals=ApprovalPolicy(yolo=True),
            emit=lambda e: events.append({**e, 'at': time.perf_counter()})), limit)
        output = outcome.output
    except Exception as exc:  # noqa: BLE001 - a failed arm is a result
        error = f'{type(exc).__name__}: {exc}'
    finally:
        sandbox._make_venv = make_venv

    requests = main_requests(db, session)
    # The last call: an earlier one may have been refused before it spent.
    fan = max((i for i, r in enumerate(requests) if 'delegate_many' in r['calls']),
              default=None)
    usage = db.session_usage(session)
    return {
        'wall_s': round(time.perf_counter() - began, 1), 'error': error,
        'generalist': {
            'requests': requests,
            'peak': max((r['input'] for r in requests), default=0),
            'sent': sum(r['input'] for r in requests),
            'before': requests[fan]['input'] if fan is not None else None,
            'after': requests[fan + 1]['input']
            if fan is not None and fan + 1 < len(requests) else None},
        'session_usage': {k: usage[k] for k in (
            'requests', 'input_tokens', 'output_tokens') if k in usage},
        'children': db.delegation_outcomes(session_id=session),
        'quotes': [e for e in events if e['type'] == 'FANOUT_PLANNED'],
        'refusals': [e for e in events if e['type'].endswith('_REFUSED')],
        'retries': [e for e in events if e['type'] == 'DELEGATION_RETRY'],
        'grade': [e for e in events if e['type'] == 'CONSOLIDATION_GRADED'],
        'child_s': spans(events, 'DELEGATION_STARTED', 'DELEGATION_COMPLETED',
                         'delegation_id'),
        'apply_and_gate_s': spans(events, 'APPLY_STARTED', 'APPLY_COMPLETED',
                                  'delegation_id'),
        'venv_s': venvs,
        'changed': git(repo, 'diff', '--stat'), 'diff': git(repo, 'diff'),
        'output': output}


async def probe(args: argparse.Namespace) -> dict:
    from codingdude.db import Database

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as home:
        os.environ['CODEDUDE_HOME'] = home
        provider = args.model.split(':', 1)[0]
        models = json.dumps(args.model)
        (Path(home) / 'config.toml').write_text(
            f'[models]\nmain = {models}\nsubagent = {models}\nfallback = {models}\n'
            f'[models.functions.main]\nthinking = "{args.thinking}"\n'
            f'[models.functions.evaluator]\nthinking = "{args.thinking}"\n'
            f'[delegation]\nmax_parallel = {args.max_parallel}\n'
            + (f'[providers.{provider}]\nbase_url = "{args.base_url}"\n'
               if args.base_url else ''), encoding='utf-8')
        db = Database.connect(Path(home))
        fill = {'task': args.task.read_text(encoding='utf-8').strip(),
                'files': ', '.join(args.files), 'gate': args.gate}
        result: dict = {'model': args.model, 'files': args.files, 'gate': args.gate,
                        'head': git(args.repo, 'rev-parse', '--short', 'HEAD').strip()}
        for name, text in (('fleet', FLEET), ('serial', SERIAL)):
            if name in args.arms:
                result[name] = await arm(
                    name, text.format(**fill), args.repo, db, args.limit)
                args.out.write_text(json.dumps(result, indent=1, default=str),
                                    encoding='utf-8')
        db._conn.close()
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--repo', type=Path, required=True, help='throwaway clone')
    parser.add_argument('--files', nargs='+', required=True)
    parser.add_argument('--task', type=Path, required=True)
    parser.add_argument('--model', required=True)
    parser.add_argument('--base-url')
    parser.add_argument('--gate', default='the project tests',
                        help="named to the serial arm; the fleet's is [fleet].gate")
    parser.add_argument('--thinking', default='low')
    parser.add_argument('--max-parallel', type=int, default=2)
    parser.add_argument('--arms', nargs='+', default=['fleet', 'serial'])
    parser.add_argument('--limit', type=float, default=1200, help='seconds per arm')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    args.repo = args.repo.resolve()
    result = asyncio.run(probe(args))
    for name in args.arms:
        r = result[name]
        g = r['generalist']
        print(f"{name}: {r['wall_s']}s, generalist peak {g['peak']} "
              f"({g['before']} -> {g['after']}), {len(g['requests'])} requests, "
              f"error {r['error']}\n{r['changed']}")


if __name__ == '__main__':
    main()
