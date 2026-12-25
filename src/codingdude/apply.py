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
"""The gated apply primitive (R111 DE-5, PRD #4 REQ-3 + REQ-6).

One operation lands a delegation's returned diff in the working tree without
retyping it, and it records that the author of the change is another agent.
Nothing applied a patch before this module: the only string in the tree was
"proposed, not applied".

**The split (design decision #200).** Everything mechanical lives here - patch
validation, all-or-nothing application, reverse-apply rollback, the author
record, the candidate collision set. The *acceptance* half (re-derived
evidence, collision verdict, signed acceptance, consolidation grading) is added
behind `ApplyVerdict` by the professional tree, which is why the whole reason
vocabulary is declared NOW and `ApplyVerdict` carries the fields it will need:
a closed half that must add a field to this file is a divergence defect.

**Two rules worth stating twice.**

- Never hand-merge, never `--3way`, never pick a side (ADR #201). A unit
  claimed twice is a `partition-collision` naming BOTH delegations, and a
  patch that does not pass `git apply --check` as it stands is refused naming
  the hunk. A merge that succeeds while being wrong is the failure this module
  exists to prevent.
- No tier can unlock a refusal. A `forbidden` path, a scope violation, a
  collision and a patch that does not apply are decided before the approval
  gate is consulted, so `--yolo` cannot apply a forbidden patch.

**Units (tech design #8 §4.5).** A unit is `(file, enclosing_symbol)` resolved
against the file's current symbols. An unresolvable hunk - non-code file, hunk
outside any definition, file absent - degrades to `file:*`, which is *coarser,
never finer*: the degradation can only create collisions, never hide one.
"""

import hashlib
import logging
import re
import subprocess  # nosec B404 - git only, argv built in this module
import tempfile
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from .delegation_result import CommandEvidence, patch_files, scope_violations

ApplyReason = Literal[
    'applied',
    'patch-does-not-apply',
    'partition-collision',
    'forbidden-path',
    'red-gate',
    'unverified-claim',
    'grading-refused',
    'depth',
    'unscoped-brief',
    'mismatch-return-vs-diff',
]

#: Reasons this (open) half can return. `red-gate`, `unverified-claim` and
#: `grading-refused` belong to the acceptance half (DE-6, DE-7, DE-8); `depth`
#: is a delegation-level refusal; `mismatch-return-vs-diff` is declared but not
#: produced here - the envelope records the child's report and the diff
#: separately (DE-1), so the comparison exists, but turning it into a refusal
#: today would refuse patches on a technicality.
OPEN_REASONS: tuple[str, ...] = (
    'applied',
    'patch-does-not-apply',
    'partition-collision',
    'forbidden-path',
    'unscoped-brief',
)

#: Future-half reasons, declared now so the vocabulary is closed (#200).
PENDING_REASONS: tuple[str, ...] = (
    'red-gate', 'unverified-claim', 'grading-refused', 'depth',
    'mismatch-return-vs-diff',
)

#: The author a delegation's change is recorded under.
AUTHOR_PREFIX = 'delegated:'


def author_for(function: str | None) -> str:
    """`delegated:<function>` — the change's author is never this agent."""
    return AUTHOR_PREFIX + (function or 'delegate')


def diff_key(patch: str) -> str:
    """sha256 of the patch text: the identity of a change, not of a commit."""
    return hashlib.sha256((patch or '').encode('utf-8')).hexdigest()


@dataclass(frozen=True)
class ApplyVerdict:
    """What `apply_delegation` answers: did this change land, and if not, why.

    `detail` names the failing hunk, file or claim - never a generic string,
    because the reader is a model deciding what to do next and "refused" alone
    leaves it nothing to act on.
    """

    delegation_id: str
    status: Literal['accepted', 'refused']
    reason: ApplyReason
    detail: str
    diff_key: str
    files_touched: list[str] = field(default_factory=list)
    units: list[str] = field(default_factory=list)
    gate: CommandEvidence | None = None
    claims: list[dict] = field(default_factory=list)
    author: str = ''
    rolled_back: bool = False

    def __post_init__(self) -> None:
        if self.status == 'accepted' and self.reason != 'applied':
            raise ValueError(
                'an accepted verdict must be reason "applied", not '
                f'{self.reason!r}'
            )
        if self.status == 'refused' and self.reason == 'applied':
            raise ValueError('a refused verdict cannot have reason "applied"')
        if self.reason not in OPEN_REASONS + PENDING_REASONS:
            raise ValueError(f'unknown apply reason {self.reason!r}')
        if not self.detail.strip():
            raise ValueError('an ApplyVerdict needs a detail naming what happened')

    @property
    def accepted(self) -> bool:
        return self.status == 'accepted'


def render_verdict(verdict: ApplyVerdict) -> str:
    """The verdict as text, for the tool's return.

    Line-oriented (`key: value`) for the same reason the envelope is: the
    reader is a model, and a JSON-escaped diff would cost tokens and still
    have to be unescaped.
    """
    lines = [
        f'delegation_id: {verdict.delegation_id}',
        f'status: {verdict.status}',
        f'reason: {verdict.reason}',
        f'detail: {verdict.detail}',
        f'diff_key: {verdict.diff_key}',
        f'author: {verdict.author or "(unknown)"}',
        'files_touched: ' + (', '.join(verdict.files_touched) or '(none)'),
        'units: ' + (', '.join(verdict.units) or '(none)'),
        f'rolled_back: {str(verdict.rolled_back).lower()}',
    ]
    if verdict.units and verdict.accepted:
        lines.append(
            'note: these units are now claimed by this delegation - a second '
            'return touching one of them is refused as a collision, not merged'
        )
    return '\n'.join(lines)


# --------------------------------------------------------------------------
# Units and collision (tech design #8 §4.5)
# --------------------------------------------------------------------------

_HUNK_RE = re.compile(
    r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@', re.MULTILINE
)
_OLD_HEADER_RE = re.compile(r'^--- (.+?)\s*$')
_NEW_HEADER_RE = re.compile(r'^\+\+\+ (.+?)\s*$')
DEV_NULL = '/dev/null'
_UNIT_SEP = ':'


def _header_path(raw: str) -> str:
    """The path out of a `---`/`+++` header, without git's `a/`/`b/` prefix."""
    path = raw.strip()
    if len(path) >= 2 and path.startswith('"') and path.endswith('"'):
        path = path[1:-1]
    if path != DEV_NULL and path[:2] in ('a/', 'b/'):
        path = path[2:]
    return path


def _patch_hunks(patch: str) -> list[tuple[str, list[int]]]:
    """`(path, touched new-side line numbers)` per file, in patch order.

    Read from the patch itself, not from a report about the patch, and driven
    by each hunk header's own line counts - so a hunk body may contain anything
    (including a line that looks like a header) and the next file's
    `--- a/other.py` is never read as a deleted line of the file before it. A
    deletion names the file by its pre-image path, because `+++ /dev/null`
    names no file.

    Only the CHANGED lines count: a hunk carries three lines of context each
    way, so counting context would make every function near a change a unit of
    it and collide two delegations that never touched the same code. An
    addition claims the line it inserts; a deletion claims the line it was
    removed before (there is no new line left to name).
    """
    files: list[tuple[str, list[int]]] = []
    current: list[int] | None = None
    old_path = ''
    new_line = 0
    old_left = new_left = 0
    for line in (patch or '').splitlines():
        if current is not None and (old_left > 0 or new_left > 0):
            marker = line[:1]
            if marker == '+':
                current.append(new_line)
                new_line += 1
                new_left -= 1
            elif marker == '-':
                current.append(max(new_line, 1))
                old_left -= 1
            elif marker == '\\':
                continue            # "\ No newline at end of file"
            else:
                new_line += 1
                old_left -= 1
                new_left -= 1
            continue
        old_header = _OLD_HEADER_RE.match(line)
        if old_header:
            old_path = _header_path(old_header.group(1))
            continue
        new_header = _NEW_HEADER_RE.match(line)
        if new_header:
            new_path = _header_path(new_header.group(1))
            current = []
            files.append((old_path if new_path == DEV_NULL else new_path,
                          current))
            old_path = ''
            continue
        hunk = _HUNK_RE.match(line)
        if hunk and current is not None:
            old_left = _hunk_count(hunk.group(2))
            new_line = int(hunk.group(3))
            new_left = _hunk_count(hunk.group(4))
    return files


def _hunk_count(group: str | None) -> int:
    """A hunk side's line count: omitted means 1, `,0` means 0."""
    return 1 if group is None else int(group)


def _line_offsets(data: bytes) -> list[int]:
    """Byte offset of each 1-based line start, plus one past the last line."""
    offsets = [0]
    for chunk in data.splitlines(keepends=True):
        offsets.append(offsets[-1] + len(chunk))
    return offsets


def symbol_spans(
    rel: str, workdir: Path,
) -> tuple[bytes, dict[str, tuple[int, int]]]:
    """The file's bytes and its qualified symbol spans (empty when unknown).

    One implementation for every language: `langs.spec_for` picks the grammar
    and `tsedit.ts_symbol_spans` walks it, so Python is not a special case.
    """
    path = workdir / rel
    if not path.is_file():
        return b'', {}
    data = path.read_bytes()
    from .langs import spec_for
    from .tsedit import ts_symbol_spans

    spec = spec_for(path.suffix)
    if spec is None:
        return data, {}
    try:
        return data, ts_symbol_spans(data, spec)
    except Exception:  # a grammar that will not parse degrades, loudly
        logging.getLogger(__name__).warning(
            'symbol spans unavailable for %s; units degrade to file:*', rel,
            exc_info=True,
        )
        return data, {}


def _units_for_lines(
    rel: str, lines: Sequence[int], data: bytes,
    spans: Mapping[str, tuple[int, int]],
) -> list[str]:
    """The unit for each changed line: narrowest enclosing symbol, else `*`."""
    if not spans or not data:
        return [f'{rel}{_UNIT_SEP}*']
    offsets = _line_offsets(data)
    found: list[str] = []
    for line in lines:
        if line < 1 or line >= len(offsets):
            found.append(f'{rel}{_UNIT_SEP}*')
            continue
        offset = offsets[line - 1]
        enclosing = [
            (end - start, name)
            for name, (start, end) in spans.items()
            if start <= offset < end
        ]
        if enclosing:
            # Narrowest span: a method inside a class is the method's unit.
            found.append(f'{rel}{_UNIT_SEP}{min(enclosing)[1]}')
        else:
            found.append(f'{rel}{_UNIT_SEP}*')
    return found


def touched_units(patch: str, workdir: Path) -> list[str]:
    """The units a patch claims: `file:symbol`, degrading to `file:*`.

    Deduplicated, in patch order. A patch that changes nothing inside a
    definition claims the honest coarse unit `file:*`, which collides with any
    other claim on that file - the safe direction, never finer.
    """
    seen: dict[str, None] = {}
    for rel, lines in _patch_hunks(patch):
        data, spans = symbol_spans(rel, workdir)
        for unit in _units_for_lines(rel, lines, data, spans):
            seen.setdefault(unit, None)
    return list(seen)


@dataclass(frozen=True)
class CollisionReport:
    """A unit claimed twice — refused, with both claims named (REQ-6)."""

    unit: str
    incoming: str
    holders: tuple[str, ...]

    def render(self) -> str:
        return (
            f'{self.unit} is claimed by {self.incoming} and already applied by '
            f'{", ".join(self.holders)} - two changes to one unit are never '
            'merged, and neither is dropped silently'
        )


def detect_collision(
    incoming: str,
    units: Sequence[str],
    applied: Mapping[str, str],
) -> CollisionReport | None:
    """Intersect this delegation's units with the applied set.

    `applied` maps unit -> the delegation that landed it. The incoming
    delegation is never its own collision: re-applying the same change is
    refused later, by git, for a reason that names the hunk.
    """
    holders: dict[str, None] = {}
    shared: str | None = None
    for unit in units:
        holder = applied.get(unit)
        if holder is None or holder == incoming:
            continue
        holders.setdefault(holder, None)
        if shared is None:
            shared = unit
    if not holders or shared is None:
        return None
    return CollisionReport(unit=shared, incoming=incoming,
                           holders=tuple(holders))


# --------------------------------------------------------------------------
# Applying
# --------------------------------------------------------------------------

#: git's own words for a hunk that does not apply, with the file and line.
_GIT_HUNK_RE = re.compile(r'error: patch failed: (.+?):(\d+)')


@dataclass(frozen=True)
class PatchAttempt:
    """The result of one git apply, and the words for it when it failed."""

    ok: bool
    detail: str
    files: list[str] = field(default_factory=list)


def _first_problem(patch: str) -> str:
    """Why a patch cannot even be read as a diff ('' when it can)."""
    if not (patch or '').strip():
        return 'the patch is empty: nothing to apply'
    if not patch_files(patch):
        return ('no unified-diff headers in the patch: expected `--- a/<file>` '
                'and `+++ b/<file>` lines before the hunks')
    if not _HUNK_RE.search(patch):
        return 'the patch has no @@ hunks: a header with no change is not a patch'
    return ''


def _failure_detail(stderr: str, patch: str) -> str:
    """Name the failing hunk from git's own message, not a bare 'refused'."""
    hunk = _GIT_HUNK_RE.search(stderr or '')
    if hunk:
        return (f'hunk at {hunk.group(1)}:{hunk.group(2)} does not apply to '
                'the current tree (no --3way, no fuzz: fix the patch or '
                're-run the delegation)')
    first = next(
        (line.strip() for line in (stderr or '').splitlines() if line.strip()),
        '',
    )
    if first:
        return f'git apply refused the patch: {first}'
    # git said nothing on stderr: the patch itself is the problem.
    return _first_problem(patch) or 'git apply refused the patch (no detail)'


def _git_apply(workdir: Path, patch: str, *flags: str) -> tuple[int, str]:
    """Run `git apply` with the patch on a temp file. No shell, no fuzz."""
    handle = tempfile.NamedTemporaryFile(
        'w', suffix='.patch', delete=False, encoding='utf-8', newline=''
    )
    target = Path(handle.name)
    try:
        with handle:
            handle.write(patch)
        # nosec B603 B607 - fixed argv, absolute interpreter not needed for
        # git, no shell, no user-controlled command string.
        proc = subprocess.run(  # nosec B603 B607
            ['git', 'apply', *flags, str(target)],
            cwd=workdir, capture_output=True, text=True,
        )
        return proc.returncode, (proc.stderr or proc.stdout or '')
    finally:
        target.unlink(missing_ok=True)


def apply_patch_checked(workdir: Path, patch: str) -> PatchAttempt:
    """Apply a unified diff all-or-nothing: `--check` first, then apply.

    No `--3way`, no fuzz, no `patch -l`: a patch that does not apply as it
    stands is refused, and the refusal names the hunk (ADR #201). `git apply`
    is already atomic across files, so a multi-file patch never half-lands.
    """
    files = patch_files(patch)
    problem = _first_problem(patch)
    if problem:
        return PatchAttempt(ok=False, detail=problem, files=files)
    code, out = _git_apply(workdir, patch, '--check')
    if code != 0:
        return PatchAttempt(
            ok=False, detail=_failure_detail(out, patch), files=files
        )
    code, out = _git_apply(workdir, patch)
    if code != 0:
        return PatchAttempt(
            ok=False, detail=_failure_detail(out, patch), files=files
        )
    return PatchAttempt(
        ok=True,
        detail=f'applied {len(files)} file(s): ' + ', '.join(files),
        files=files,
    )


def reverse_apply(workdir: Path, patch: str) -> PatchAttempt:
    """Undo an applied patch exactly - the rollback of an accepted change.

    `git apply -R` restores the bytes it took, so a failed acceptance check
    leaves no residue and no reconstruction is needed.
    """
    problem = _first_problem(patch)
    if problem:
        return PatchAttempt(ok=False, detail=problem, files=[])
    code, out = _git_apply(workdir, patch, '-R', '--check')
    if code != 0:
        return PatchAttempt(ok=False, detail=_failure_detail(out, patch))
    code, out = _git_apply(workdir, patch, '-R')
    if code != 0:
        return PatchAttempt(ok=False, detail=_failure_detail(out, patch))
    return PatchAttempt(ok=True, detail='reverse-applied the patch')


# --------------------------------------------------------------------------
# The run-scoped ledger and the apply operation
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class DelegatedChange:
    """One returned delegation, as the apply operation needs it."""

    delegation_id: str
    function: str | None
    diff: str
    files_in_scope: tuple[str, ...] | None
    forbidden: tuple[str, ...] = ()


class DelegationLedger:
    """Run-scoped record of returned delegations, keyed by delegation id.

    No DB: a patch is a decision seconds old, and a stale plan is worse than an
    absent one (the rule the fan-out plan registry follows, tech design #8
    §4.3). The ledger also remembers which delegation landed which unit, which
    is the collision set (REQ-6).
    """

    def __init__(self) -> None:
        self._changes: dict[str, DelegatedChange] = {}
        self._applied: dict[str, str] = {}

    def record(
        self,
        delegation_id: str,
        *,
        function: str | None = None,
        diff: str = '',
        files_in_scope: Sequence[str] | None = None,
        forbidden: Sequence[str] = (),
    ) -> DelegatedChange:
        change = DelegatedChange(
            delegation_id=delegation_id,
            function=function,
            diff=diff or '',
            files_in_scope=(
                None if files_in_scope is None else tuple(files_in_scope)
            ),
            forbidden=tuple(forbidden),
        )
        self._changes[delegation_id] = change
        return change

    def get(self, delegation_id: str) -> DelegatedChange | None:
        return self._changes.get(delegation_id)

    def known(self) -> list[str]:
        return list(self._changes)

    @property
    def applied_units(self) -> dict[str, str]:
        return dict(self._applied)

    def record_applied(self, delegation_id: str, units: Sequence[str]) -> None:
        for unit in units:
            self._applied[unit] = delegation_id


#: The gate hook: awaited after every check no tier can unlock has passed, so a
#: refusal never asks the user for consent first.
BeforeApply = Callable[[DelegatedChange, list[str], list[str]], Awaitable[None]]


def _refused(
    change: DelegatedChange, reason: ApplyReason, detail: str,
    units: Sequence[str], files: Sequence[str],
) -> ApplyVerdict:
    return ApplyVerdict(
        delegation_id=change.delegation_id,
        status='refused',
        reason=reason,
        detail=detail,
        diff_key=diff_key(change.diff),
        files_touched=list(files),
        units=list(units),
        author=author_for(change.function),
    )


async def apply_delegation(
    ledger: DelegationLedger,
    workdir: Path,
    delegation_id: str,
    *,
    plan_id: str = '',
    before_apply: BeforeApply | None = None,
) -> ApplyVerdict:
    """Land one delegation's returned patch in the tree, gated (REQ-3, REQ-6).

    The order is the contract: every refusal no tier can unlock is decided
    BEFORE `before_apply` is awaited, then the patch is checked and applied,
    and only then are its units recorded as claimed. `plan_id` is carried into
    the detail when present; the collision set is the ledger's, so a plan is
    never needed to refuse a double claim.

    An unknown `delegation_id` is refused rather than guessed at: the id in the
    envelope must be the id passed here.
    """
    change = ledger.get(delegation_id)
    if change is None:
        return ApplyVerdict(
            delegation_id=delegation_id,
            status='refused',
            reason='mismatch-return-vs-diff',
            detail=(
                f'no returned delegation with id {delegation_id!r} in this run '
                f'(known: {", ".join(ledger.known()) or "none"}) - the id in '
                'the envelope must be the id passed here'
            ),
            diff_key=diff_key(''),
            author=author_for(None),
        )
    files = patch_files(change.diff)
    units = touched_units(change.diff, workdir)
    if not change.diff.strip():
        return _refused(
            change, 'patch-does-not-apply',
            'the delegation returned no patch: there is nothing to apply',
            units, files,
        )
    if change.files_in_scope is None:
        # A research delegation declares no boundary, so no patch of its can be
        # checked against one (DE-2 refuses this brief at delegation time; this
        # is the same refusal at the other end of the pipe).
        return _refused(
            change, 'unscoped-brief',
            'the brief stated no files_in_scope: a change with no boundary '
            'cannot be applied',
            units, files,
        )
    violations = scope_violations(files, change.files_in_scope, change.forbidden)
    if violations:
        return _refused(
            change, 'forbidden-path',
            'the patch touches paths the brief excluded: '
            + '; '.join(violations),
            units, files,
        )
    collision = detect_collision(delegation_id, units, ledger.applied_units)
    if collision is not None:
        return _refused(change, 'partition-collision', collision.render(),
                        units, files)
    if before_apply is not None:
        await before_apply(change, units, files)
    attempt = apply_patch_checked(workdir, change.diff)
    if not attempt.ok:
        return _refused(change, 'patch-does-not-apply', attempt.detail,
                        units, files)
    ledger.record_applied(delegation_id, units)
    detail = attempt.detail
    if plan_id:
        detail += f' (plan {plan_id})'
    return ApplyVerdict(
        delegation_id=delegation_id,
        status='accepted',
        reason='applied',
        detail=detail,
        diff_key=diff_key(change.diff),
        files_touched=files,
        units=units,
        author=author_for(change.function),
    )
