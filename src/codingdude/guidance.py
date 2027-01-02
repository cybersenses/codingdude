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
#
"""Guidance blocks appended to the system instructions (user-feedback
round 1): real platform facts and the behavioral contract the user asked
to be enforced at instruction level.
"""

from __future__ import annotations

import platform
import sys
from pathlib import Path


def platform_block(workdir: Path) -> str:
    """The machine the agent is actually running on — prevents the classic
    'this is not a Windows machine' mistake on a Windows host."""
    return (
        '\n\n## Platform (facts, verified — never assume otherwise)\n'
        f'- OS: {platform.system()} {platform.release()} ({sys.platform})\n'
        f'- Python: {sys.version.split()[0]}\n'
        f'- Project directory: {workdir}\n'
        'Path handling must match this platform (drive letters / separators).'
    )


def contract_block() -> str:
    """Behavioral contract distilled from user feedback. Instruction-level
    by design — no mechanical gate."""
    return (
        '\n\n## Working contract\n'
        '- If the request asks you to evaluate, assess, review, or give an '
        'opinion: report findings only. Do NOT start fixing anything until '
        'asked.\n'
        '- If you ask the user a question (ask_user or a choice card): stop '
        'and wait for the answer. Never answer your own question and plow '
        'ahead.\n'
        '- Plan before non-trivial work and state the plan first; never '
        'bypass planning.\n'
        '- On a missing dependency (runtime, package, CLI): check whether it '
        'is available and offer to install it — do not just report it '
        'missing.\n'
        '- Be terse. No information overload.'
    )


def checks_block(workdir: Path) -> str:
    """Which checks the main agent runs before it says it is done.

    A whole suite can take longer than the edits it checks: one ticket 374 run
    had working code after 758 s and spent the rest of its 1,500 s on the
    suite. Only a check the project declared is named: the default for a
    Python project is the whole suite.
    """
    from .acceptance import resolve_gate_command

    gate = resolve_gate_command(workdir)
    quick = (
        f"run this project's quick check: `{gate.command}`"
        if gate is not None and gate.source == 'project'
        else 'run the tests that cover the files you changed'
    )
    return (
        '\n\n## Checking your work\n'
        f'- After a change, {quick}. Also check that every module that '
        'imports a changed file still loads.\n'
        '- Do not run the whole test suite on your own: it can take longer '
        'than the work. Run it only when the user asks for it or a push '
        'needs it, and say in your summary when you did not run it.'
    )


def short_route_block() -> str:
    """How a small change skips the design and review rounds (#507).

    The numbers are the ones `short_route.measure` enforces: the model may
    expect a change to be small, only the code decides that it was.
    """
    from .short_route import MAX_FILES, MAX_LINES

    return (
        '\n\n## Small changes: the short route\n'
        f'- A change of at most {MAX_FILES} source files and {MAX_LINES} changed '
        'lines, away from security, data, dependencies and the checks '
        'themselves, goes: build, related tests, finish. No design round, no '
        'reviewer or evaluator round, no milestone steps.\n'
        '- When it is built, call finish_small_change. It measures the change '
        'and runs the related tests, so do not run them yourself first. If it '
        'answers "full route", take the normal steps.\n'
        '- It does not close a ticket, and a push still needs the user.\n'
        '- A review the user asks for is always done.'
    )
