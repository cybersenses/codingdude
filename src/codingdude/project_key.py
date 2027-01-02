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
"""Which project a folder belongs to (#504).

A session that runs beside another one works in its own copy of the project.
Its files are the copy's, but its tickets, notes and memory are the project's.
Every store that files rows by folder asks here, so that rule has one home.
Imports nothing from the package: the stores and the config load it.
"""

from pathlib import Path

WORKTREE_DIRNAME = '.codingdude-worktrees'
#: A copy the server made for a session, see `session_copies`. It is not an
#: agent's copy: nothing but the server may remove it.
SESSION_PREFIX = 'session-'


def project_root(workdir: str | Path) -> Path:
    """The project a folder belongs to: itself, or for a session's own copy
    (#504) the project the copy was made from."""
    path = Path(workdir)
    for root in path.parents:
        if root.name == WORKTREE_DIRNAME and path.relative_to(
                root).parts[0].startswith(SESSION_PREFIX):
            return root.parent
    return path


def project_key(workdir: str) -> str:
    """`project_root` as the text the stores file their rows under. A folder
    that is not a session's copy comes back exactly as given."""
    if WORKTREE_DIRNAME not in workdir:
        return workdir
    root = project_root(workdir)
    return workdir if root == Path(workdir) else str(root)
