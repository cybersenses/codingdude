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
"""Why a delegation or its return was refused, in one closed vocabulary (DE-9).

Every `DELEGATION_REFUSED` and `APPLY_REFUSED` event carries one of
`REFUSAL_REASONS`, so refusals can be counted across the trace (PRD #4 REQ-14).
`ApplyVerdict.reason` is finer - it tells the agent what to do next - and maps
onto this set here, in one place.
"""

from typing import Literal, get_args

from .apply import ApplyReason

RefusalReason = Literal[
    'depth',              # a child tried to delegate
    'unscoped-brief',     # the brief names no boundary
    'collision',          # two changes claim one unit
    'forbidden-path',     # the change touches what the brief forbids
    'scope-violation',    # the change touches what the brief does not name
    'evidence-mismatch',  # what came back is not what was claimed
    'budget-exhausted',   # nothing left to spend
    'red-gate',           # the gate failed, or there is none to prove it with
]
REFUSAL_REASONS: tuple[str, ...] = get_args(RefusalReason)

_BY_APPLY_REASON: dict[str, RefusalReason] = {
    'depth': 'depth',
    'unscoped-brief': 'unscoped-brief',
    'partition-collision': 'collision',
    'forbidden-path': 'forbidden-path',
    'scope-violation': 'scope-violation',
    'red-gate': 'red-gate',
    # The return said one thing and the re-run, the grader, the tree or the
    # ledger said another: a false claim, a change that is not what was
    # claimed, a patch that is not a change to this tree, an unknown return.
    'unverified-claim': 'evidence-mismatch',
    'grading-refused': 'evidence-mismatch',
    'patch-does-not-apply': 'evidence-mismatch',
    'mismatch-return-vs-diff': 'evidence-mismatch',
}


def refusal_reason(reason: ApplyReason) -> RefusalReason:
    """The closed-set reason for a refused `ApplyVerdict`."""
    return _BY_APPLY_REASON[reason]
