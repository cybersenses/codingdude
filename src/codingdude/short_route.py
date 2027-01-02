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
"""The short route: a small change gets build, related tests and finish (#507).

Design and review rounds cost the same for a two-line fix as for a feature.
This module decides, from git alone, whether a change is small enough to skip
them. The model never decides it: `finish_small_change` measures the change,
runs the related tests, and records which content passed. `git_push` takes that
record in place of a recorded review, and measures again, so work that grew
since is back on the normal route.

What it does not do: it never closes a ticket (that stays with the evaluator's
PASS or the user), and it never pushes without the user's consent.

Ceiling: as with `review_gate`, the record is a file per clone that a shell
command could forge.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .acceptance import GATE_TIMEOUT_SECONDS, resolve_gate_command, run_gate
from .covering import cover_files, covering_tests, covering_tests_within, is_test_file
from .execution import _git, content_tree
from .review_gate import DEFAULT_BASE, EMPTY_TREE, record_path

#: A small change: at most this many source files and changed lines. Tests and
#: documents do not count, or writing a good test would cost a review round.
MAX_FILES = 3
MAX_LINES = 100
#: What the related tests may spend when the project declares no quick check.
TEST_BUDGET_SECONDS = 300
RECORD_NAME = 'short_route.json'

#: Words in a path that mean a mistake there is expensive, whatever its size.
_RISKY_WORDS = frozenset((
    'auth', 'authentication', 'authorization', 'login', 'password', 'passwords',
    'secret', 'secrets', 'credential', 'credentials', 'security', 'crypto',
    'permission', 'permissions', 'approval', 'approvals', 'payment', 'payments',
    'billing', 'migration', 'migrations', 'schema', 'db', 'database', 'sql',
))
#: Dependencies, build and agent rules: they change more than their own lines.
_RISKY_NAMES = frozenset((
    'pyproject.toml', 'setup.py', 'setup.cfg', 'uv.lock', 'poetry.lock',
    'package.json', 'package-lock.json', 'yarn.lock', 'pnpm-lock.yaml',
    'dockerfile', 'agent.md', 'agents.md', 'claude.md', 'directives.md',
    '.codingdude.toml', 'gates.bat',
))
#: CodingDude's own checks: they may not wave their own changes through.
_OWN_CHECKS = frozenset(
    f'src/codingdude/{name}.py' for name in (
        'acceptance', 'covering', 'evaluator', 'execution', 'review_gate',
        'short_route'))
_DOC_SUFFIXES = frozenset(('.md', '.rst'))
#: Files no test can be expected to import.
_UNTESTED_SUFFIXES = frozenset((
    '.css', '.scss', '.svg', '.png', '.jpg', '.jpeg', '.gif', '.webp', '.ico',
    '.txt', '.md', '.rst',
))


@dataclass(frozen=True)
class Route:
    """Which route a change takes, and why."""

    short: bool
    reason: str
    #: The changed source files: what the related tests have to cover.
    sources: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()


def _words(rel: str) -> set[str]:
    spaced = re.sub(r'(?<=[a-z0-9])(?=[A-Z])', ' ', rel)
    return {w.lower() for w in re.split(r'[^A-Za-z0-9]+', spaced) if w}


def _is_generated(rel: str) -> bool:
    return '__pycache__/' in rel or '.pytest_cache/' in rel or rel.endswith('.pyc')


def _is_document(rel: str) -> bool:
    """A document for people: in the root or under `docs`. A prompt kept as
    Markdown inside the source is code."""
    path = PurePosixPath(rel)
    return path.suffix.lower() in _DOC_SUFFIXES and (
        len(path.parts) == 1 or path.parts[0].lower() in ('docs', 'doc'))


def _risk(rel: str) -> str:
    """Why this file never takes the short route, or ''."""
    name = PurePosixPath(rel).name.lower()
    if rel.startswith(('.github/', '.githooks/')) or name in _RISKY_NAMES \
            or name.startswith('requirements') and name.endswith('.txt'):
        return f'{rel} changes the build, the dependencies or the rules'
    if rel in _OWN_CHECKS or rel.startswith('tools/gate_'):
        return f'{rel} is one of the checks themselves'
    if _is_document(rel) or is_test_file(rel):
        return ''
    hits = sorted(_words(rel) & _RISKY_WORDS)
    return f'{rel} touches security or data ("{hits[0]}")' if hits else ''


def _numstat(workdir: Path, old: str, new: str) -> list[tuple[int, int, str]] | None:
    """(added, removed, path) per changed file; None when git cannot answer."""
    out = _git(str(workdir), 'diff', '--numstat', '--no-renames', old, new)
    if out is None:
        return None
    rows = []
    for line in out.splitlines():
        added, removed, rel = line.split('\t', 2)
        # A binary file counts as a file without lines.
        rows.append((int(added) if added.isdigit() else 0,
                     int(removed) if removed.isdigit() else 0, rel.strip('"')))
    return [row for row in rows if not _is_generated(row[2])]


def _base(workdir: Path) -> str:
    """Where the change starts: the published main branch.

    With a remote but nothing published the whole content is new, as it is for
    the review gate. A project without any remote is measured from its local
    main branch: nothing can be pushed from it, so the answer is only advice.
    """
    for ref in (DEFAULT_BASE, 'origin/HEAD', 'origin/master'):
        if base := _git(str(workdir), 'merge-base', ref, 'HEAD'):
            return base
    if _git(str(workdir), 'remote') == '':
        for ref in ('main', 'master', 'HEAD'):
            if base := _git(str(workdir), 'merge-base', ref, 'HEAD'):
                return base
    return EMPTY_TREE


def measure(workdir: Path, tree: str) -> Route:
    """The route of the change between the base and `tree`."""
    rows = _numstat(workdir, _base(workdir), tree)
    if rows is None:
        return Route(False, 'git could not say what changed')
    if not rows:
        return Route(False, 'nothing changed')
    changed = tuple(rel for _, _, rel in rows)
    source = [r for r in rows if not is_test_file(r[2]) and not _is_document(r[2])]
    tests = [r for r in rows if is_test_file(r[2])]
    lines = sum(added + removed for added, removed, _ in source)
    why = [risk for rel in changed if (risk := _risk(rel))]
    if len(source) > MAX_FILES:
        why.append(f'{len(source)} source files changed, the limit is {MAX_FILES}')
    if lines > MAX_LINES:
        why.append(f'{lines} source lines changed, the limit is {MAX_LINES}')
    if sum(r[1] for r in tests) > sum(r[0] for r in tests):
        why.append('more test lines were removed than added')
    sources = tuple(rel for _, _, rel in source)
    if why:
        return Route(False, '; '.join(why), sources, changed)
    return Route(True, f'{len(source)} source file(s), {lines} changed line(s)',
                 sources, changed)


def _record_file(workdir: Path) -> Path:
    return record_path(workdir).with_name(RECORD_NAME)


def project_gate(workdir: Path) -> str:
    """The project's quick check, or '' when only the related tests are left.

    The default of a Python or npm project is its whole suite, which is what the
    short route avoids; only a declared gate or a `gates.bat` counts.
    """
    gate = resolve_gate_command(workdir)
    if gate is None or (gate.source != 'project' and 'gates.bat' not in gate.command):
        return ''
    return gate.command


async def _related_tests(workdir: Path, route: Route) -> tuple[bool, str]:
    """Run the tests of the changed files: (did they pass, what they said)."""
    changed = [rel for rel in route.changed if (workdir / rel).is_file()]
    report = await cover_files(workdir, changed, budget_seconds=TEST_BUDGET_SECONDS)
    if report.reason == 'no-covering-tests':
        return True, 'no test imports the changed files, and none needs to'
    direct = set(covering_tests_within(workdir, changed, 1))
    missed = sorted(direct & set(report.left_for_full_run))
    if report.reason == 'passed-so-far' and not missed:
        return True, report.render()
    return report.reason == 'passed', report.render()


async def finish(workdir: Path, gate: str) -> tuple[bool, str]:
    """Measure, test and record: (on the short route and green, the answer).

    `gate` is `project_gate(workdir)`, cleared by the caller's approval policy.
    """
    before = content_tree(str(workdir))
    if before is None:
        return False, 'full route: git could not read the project'
    route = measure(workdir, before)
    if not route.short:
        return False, (
            f'full route: {route.reason}. Use the normal steps: a review of the '
            'change, then record_review before a push.')
    gone = [rel for rel in route.sources if not (workdir / rel).is_file()]
    if gone:
        return False, (
            f'full route: {", ".join(gone)} was deleted, so no related test can '
            'be chosen for it. Use the normal steps, with a review.')
    untested = [
        rel for rel in route.sources
        if PurePosixPath(rel).suffix.lower() not in _UNTESTED_SUFFIXES
        and not covering_tests(workdir, [rel])]
    if untested:
        return False, (
            f'not finished: no test covers {", ".join(untested)}. Add a test and '
            'call this again, or use the normal route with a review.')
    if gate:
        evidence = await run_gate(workdir, gate, GATE_TIMEOUT_SECONDS)
        ok = evidence.exit_code == 0
        said = f'`{gate}` exited {evidence.exit_code}: {evidence.key_output_line}'
    else:
        ok, said = await _related_tests(workdir, route)
    if not ok:
        return False, f'not finished, the check is red:\n{said}'
    after = content_tree(str(workdir))
    if after is None or _numstat(workdir, before, after) != []:
        return False, ('not finished: files changed while the check ran. '
                       'Call this again.')
    path = _record_file(workdir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'tree': after, 'check': said}, indent=2),
                    encoding='utf-8')
    return True, (
        f'short route: {route.reason}. {said}\n'
        'Done: no design or review round is needed for this content. Commit it '
        'as it is; git_push accepts it without record_review. A ticket stays '
        'open: release it with "released" and say that it waits for closing.')


def push_objection(workdir: Path, remote: str, branch: str) -> str | None:
    """Why this push still needs a recorded review, or None when it does not.

    The committed files are compared with the ones that passed, so committing
    keeps the pass and changing one byte voids it. Compiled files the check
    itself left behind do not count.
    """
    try:
        recorded = json.loads(_record_file(workdir).read_text(encoding='utf-8'))['tree']
    except (OSError, ValueError, KeyError, TypeError):
        return 'finish_small_change has not passed here'
    if remote != 'origin':
        return f'it measures against origin, not {remote}'
    if _git(str(workdir), 'rev-parse', 'HEAD') != _git(
            str(workdir), 'rev-parse', '--verify', f'refs/heads/{branch}'):
        return f'{branch} is not the branch that is checked out'
    tree = _git(str(workdir), 'rev-parse', '--verify', 'HEAD^{tree}')
    if tree is None or _numstat(workdir, str(recorded), tree) != []:
        return 'the commit is not the content that finish_small_change passed'
    route = measure(workdir, tree)
    return None if route.short else route.reason
