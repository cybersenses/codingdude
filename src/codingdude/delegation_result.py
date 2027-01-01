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
"""The delegation return envelope (R111 DE-1, PRD #4 REQ-2).

A delegation answers with a structured result, not prose with an appendix.
The split is deliberate (tech design #8 §3.3): the **child** contributes only
what the wrapper cannot know - claim, commands, files touched, what it could
not do - in ONE fenced `delegation-result` block; the **wrapper** writes
everything else (`delegation_id`, `function`, `model`, `spend`, `diff`,
`status`) because it is the tool that has those facts.

Consequence: the envelope can never be missing. A child that ignores the
contract yields `claim_source='prose'` and a recorded defect, which is a
visible gap (REQ-14) instead of a silent one - and `parse_result_block` is
total, so a malformed block never fails a run that already spent money.
"""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

Status = Literal['returned', 'aborted', 'budget', 'refused']
ClaimSource = Literal['block', 'prose']

#: The fence the child writes its contribution in.
BLOCK_LANG = 'delegation-result'
#: The fence the wrapper renders the whole result in - a different word on
#: purpose, so re-parsing a finished return can never read the wrapper's own
#: rendering back as a child's answer.
ENVELOPE_LANG = 'delegation-envelope'

TESTS_EXCERPT_CAP = 4000
CLAIM_CAP = 500
NO_CLAIM = '(no claim returned)'

_BLOCK_RE = re.compile(
    r'```' + re.escape(BLOCK_LANG) + r'[ \t]*\r?\n(.*?)```', re.DOTALL
)


@dataclass(frozen=True)
class CommandEvidence:
    """One command a delegation ran, and what it said."""

    command: str
    exit_code: int
    key_output_line: str


@dataclass(frozen=True)
class DelegationResult:
    """What a delegation returns: claim, change, evidence, spend.

    Invariants (checked in `__post_init__`, so a caller cannot build an
    envelope that cannot be read):
    - `status == 'returned'` requires a non-empty `claim`.
    - any other status requires a non-empty `reason`.
    - `diff` is exactly what git produced in the sandbox worktree.
    """

    delegation_id: str
    function: str | None
    model: str
    status: Status
    claim: str
    claim_source: ClaimSource
    diff: str
    files_touched: list[str]
    commands: list[CommandEvidence]
    tests: str | None
    could_not_do: list[str]
    scope_violations: list[str]
    spend: dict
    reason: str | None = None
    tree: str = ''
    defects: list[str] = field(default_factory=list)
    #: The child wrote a block and it could not be parsed - a different
    #: failure from writing no block at all, so it is a flag and not a note
    #: in `defects` (tech design #8 §6, envelope drift).
    unparsed: bool = False

    def __post_init__(self) -> None:
        if self.status == 'returned' and not self.claim.strip():
            raise ValueError('a returned DelegationResult needs a claim')
        if self.status != 'returned' and not (self.reason or '').strip():
            raise ValueError(
                f'a {self.status} DelegationResult needs a reason'
            )


def collapse(text: str, cap: int) -> str:
    """One line, whitespace collapsed, capped - for envelope scalars."""
    flat = ' '.join(text.split())
    return flat if len(flat) <= cap else flat[: cap - 1] + '…'


def _as_str_list(value: object, name: str, defects: list[str]) -> list[str]:
    """Coerce a list-of-strings field, recording what had to be dropped."""
    if not isinstance(value, list):
        defects.append(f'{name}: expected a list, got {type(value).__name__}')
        return []
    kept = []
    for i, item in enumerate(value):
        if isinstance(item, str) and item.strip():
            kept.append(item.strip())
        else:
            defects.append(f'{name}[{i}]: dropped {item!r}')
    return kept


def _as_commands(value: object, defects: list[str]) -> list[CommandEvidence]:
    """Coerce the child's `commands` list; a bad row is dropped, not raised."""
    if not isinstance(value, list):
        defects.append(f'commands: expected a list, got {type(value).__name__}')
        return []
    kept: list[CommandEvidence] = []
    for i, row in enumerate(value):
        if not isinstance(row, dict):
            defects.append(f'commands[{i}]: dropped {row!r}')
            continue
        command = row.get('command')
        code = row.get('exit_code')
        line = row.get('key_output_line', '')
        if not isinstance(command, str) or not command.strip():
            defects.append(f'commands[{i}]: dropped, no command')
            continue
        if isinstance(code, bool) or not isinstance(code, int):
            defects.append(f'commands[{i}]: dropped, exit_code={code!r}')
            continue
        if not isinstance(line, str):
            defects.append(f'commands[{i}]: dropped, key_output_line={line!r}')
            continue
        kept.append(CommandEvidence(
            command=collapse(command, 200),
            exit_code=code,
            key_output_line=collapse(line, 200),
        ))
    return kept


def parse_result_block(text: str) -> tuple[dict | None, str]:
    """The child's `delegation-result` block: `(payload, defect)`.

    Pure and total: never raises, never loses the run. The LAST block wins (a
    child that restates its result has superseded itself). Unknown keys are
    ignored; wrong types are dropped and named in the defect, which is `''`
    when the block parsed clean. `(None, 'no block')` means the child ignored
    the contract - the caller records `claim_source='prose'`.
    """
    blocks = _BLOCK_RE.findall(text or '')
    if not blocks:
        return None, 'no delegation-result block in the return'
    try:
        payload = json.loads(blocks[-1])
    except ValueError as exc:
        return None, f'delegation-result block is not valid JSON: {exc}'
    if not isinstance(payload, dict):
        return None, (
            'delegation-result block must be a JSON object, got '
            f'{type(payload).__name__}'
        )
    defects: list[str] = []
    parsed: dict = {}
    claim = payload.get('claim')
    if isinstance(claim, str) and claim.strip():
        parsed['claim'] = collapse(claim, CLAIM_CAP)
    elif claim is not None:
        defects.append(f'claim: dropped {claim!r}')
    parsed['commands'] = _as_commands(payload.get('commands', []), defects)
    parsed['files_touched'] = _as_str_list(
        payload.get('files_touched', []), 'files_touched', defects
    )
    parsed['could_not_do'] = _as_str_list(
        payload.get('could_not_do', []), 'could_not_do', defects
    )
    tests = payload.get('tests')
    if isinstance(tests, str) and tests.strip():
        parsed['tests'] = tests[:TESTS_EXCERPT_CAP]
    elif tests is not None:
        defects.append(f'tests: dropped {tests!r}')
    return parsed, '; '.join(defects)


def has_result_block(text: str) -> bool:
    """Did the child write a `delegation-result` block at all?

    Distinct from "did it parse": a child that wrote no block ignored the
    contract (`claim_source='prose'`), one that wrote a malformed block
    answered it badly (`unparsed=True`). The two are different failures and
    the envelope says which (tech design #8 §6).
    """
    return bool(_BLOCK_RE.search(text or ''))


def prose_claim(child_output: str) -> str:
    """The child's first substantive line - the claim when it wrote no block."""
    for line in (child_output or '').splitlines():
        stripped = line.strip().lstrip('#>*-').strip()
        if stripped:
            return collapse(stripped, CLAIM_CAP)
    return NO_CLAIM


def scope_violations(
    files_touched: Sequence[str],
    files_in_scope: Sequence[str] | None,
    forbidden: Sequence[str] = (),
) -> list[str]:
    """Files the delegation touched that its brief did not allow it to.

    `files_in_scope=None` means the brief stated no scope (DE-2 refuses such a
    brief for `write=True` delegations), so only `forbidden` is checked.
    Matching is by path prefix on whole components, so `src/a.py` in scope
    does not admit `src/a.pyc`.
    """
    violations: list[str] = []
    forbidden_norm = [f.replace('\\', '/').strip('/') for f in forbidden]
    scope_norm = (
        None if files_in_scope is None
        else [f.replace('\\', '/').strip('/') for f in files_in_scope]
    )
    for raw in files_touched:
        path = raw.replace('\\', '/').strip('/')
        for banned in forbidden_norm:
            if path == banned or path.startswith(banned + '/'):
                violations.append(f'{raw} (forbidden)')
                break
        else:
            if scope_norm is None:
                continue
            if not any(
                path == allowed or path.startswith(allowed + '/')
                for allowed in scope_norm
            ):
                violations.append(f'{raw} (outside files_in_scope)')
    return violations


def assemble_result(
    *,
    delegation_id: str,
    function: str | None,
    model: str,
    child_output: str = '',
    status: Status = 'returned',
    diff: str = '',
    spend: dict | None = None,
    reason: str | None = None,
    tree: str = '',
    files_in_scope: Sequence[str] | None = None,
    forbidden: Sequence[str] = (),
) -> DelegationResult:
    """The wrapper's seam: what the tool knows + what the child reported.

    `files_touched` is the child's report when it gave one and the diff's own
    file list otherwise - so a child that forgot to list its edits still has
    the truth computed for it, and one that did list them is checked against
    the brief.
    """
    payload, defect = parse_result_block(child_output)
    defects = [defect] if defect else []
    block_written = has_result_block(child_output)
    from_block = payload is not None
    if payload is None:
        payload = {}
    claim = payload.get('claim') or prose_claim(child_output)
    files_touched = payload.get('files_touched') or patch_files(diff)
    return DelegationResult(
        delegation_id=delegation_id,
        function=function,
        model=model,
        status=status,
        claim=claim,
        claim_source='block' if from_block else 'prose',
        diff=diff,
        files_touched=files_touched,
        commands=payload.get('commands', []),
        tests=payload.get('tests'),
        could_not_do=payload.get('could_not_do', []),
        scope_violations=scope_violations(
            files_touched, files_in_scope, forbidden
        ),
        spend=dict(spend or {}),
        reason=reason,
        tree=tree,
        defects=defects,
        unparsed=block_written and not from_block,
    )


_PATCH_FILE_RE = re.compile(r'^(?:\+\+\+|---) [ab]/(.+)$', re.MULTILINE)


def patch_files(diff: str) -> list[str]:
    """The files a unified diff touches, in first-seen order.

    Read from the `--- a/…` / `+++ b/…` headers so a delegation that reported
    no `files_touched` still has its edit list computed from the patch it
    actually produced.
    """
    seen: dict[str, None] = {}
    for match in _PATCH_FILE_RE.finditer(diff or ''):
        path = match.group(1).strip()
        if path and path != '/dev/null':
            seen.setdefault(path, None)
    return list(seen)


def result_block_instruction() -> str:
    """The child-side contract, appended to every delegation's run input.

    One place: the same words for research and coding delegations, so the
    block's shape cannot drift between the two prompts (DE-2 changes the brief,
    not this).
    """
    return (
        'End your answer with exactly one fenced block in this shape, and put '
        'the values in JSON:\n'
        f'```{BLOCK_LANG}\n'
        '{"claim": "one sentence: what you did", '
        '"commands": [{"command": "pytest -q", "exit_code": 0, '
        '"key_output_line": "12 passed"}], '
        '"files_touched": ["path/you/changed.py"], '
        '"could_not_do": ["anything you could not finish"], '
        '"tests": "the test output, or omit"}\n'
        '```\n'
        'Report only what you observed: an unchecked claim in this block is '
        'worse than an empty list, because the parent re-runs the gate.'
    )


def render_envelope(result: DelegationResult) -> str:
    """The envelope as text, appended to the delegation's return.

    The envelope is itself one fenced `delegation-envelope` block so a reader
    (model or parser) can find its edges, and its body is line-oriented
    (`key: value`) because the reader is a model: JSON-escaping a diff would
    cost tokens and still have to be unescaped. The diff and the test excerpt
    keep their own fenced blocks AFTER it - inside the envelope a ``` in a
    diff would end the fence.
    """
    spend = result.spend
    cost = spend.get('cost_usd')
    lines = [
        f'delegation_id: {result.delegation_id}',
        f'function: {result.function or "(none)"}',
        f'model: {result.model}',
        f'status: {result.status}',
        f'claim_source: {result.claim_source}',
        f'unparsed: {str(result.unparsed).lower()}',
        f'claim: {result.claim}',
        'files_touched: '
        + (', '.join(result.files_touched) or '(none)'),
        *([f'tree: {result.tree}'] if result.tree else []),
        'could_not_do: '
        + ('; '.join(result.could_not_do) or '(none)'),
        'scope_violations: '
        + ('; '.join(result.scope_violations) or '(none)'),
        'spend: '
        + f'{spend.get("requests", 0)} requests, '
        + f'{spend.get("input_tokens", 0)} in / '
        + f'{spend.get("output_tokens", 0)} out, '
        + (f'${cost:.4f}' if isinstance(cost, (int, float)) else 'cost n/a'),
    ]
    if result.commands:
        lines.append('commands:')
        lines.extend(
            f'  - {c.command} -> exit {c.exit_code}'
            + (f' ({c.key_output_line})' if c.key_output_line else '')
            for c in result.commands
        )
    else:
        lines.append('commands: (none reported)')
    if result.reason:
        lines.append(f'reason: {result.reason}')
    if result.defects:
        lines.append('envelope_defects: ' + '; '.join(result.defects))
    parts = [
        f'\n```{ENVELOPE_LANG}\n' + '\n'.join(lines) + '\n```'
    ]
    if result.tests:
        parts.append(f'Tests reported by the delegation:\n{result.tests}')
    if result.diff:
        parts.append(
            'Sandbox diff (proposed, not applied):\n'
            f'```diff\n{result.diff}\n```'
        )
    return '\n\n'.join(parts)
