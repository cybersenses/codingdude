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
"""Closing a ticket compares the files of the copy the evaluator graded."""

from __future__ import annotations

import shutil

from fleet import git, make_repo

from codingdude.execution import ExecutionStore, content_tree
from codingdude.roadmap import RoadmapStore


def test_graded_copy_closes_despite_session_edits(db, tmp_path):
    repo = make_repo(tmp_path)
    copy_path = tmp_path / 'copy'
    shutil.copytree(repo, copy_path)
    ticket_id = RoadmapStore(db).create_ticket(str(repo), 'set alpha', 'alpha must be 2')
    execution = ExecutionStore(db, str(repo))
    attempt = execution.claim(ticket_id, 's1', plan_steps=['step'])
    execution.record_evaluation(
        attempt['id'],
        {'trigger': 'manual', 'verdict': 'PASS', 'summary': 'ok', 'findings': [],
         'tree': content_tree(str(copy_path)), 'graded_workdir': str(copy_path)},
    )
    assert execution.close_objection(ticket_id, content_tree(str(repo))) is None

    (copy_path / 'src' / 'alpha.py').write_text('ALPHA = 2\n')
    assert 'files changed after the evaluator said PASS' in (
        execution.close_objection(ticket_id, content_tree(str(repo)))
    )

    git(copy_path, 'reset', '--hard')
    (repo / 'src' / 'alpha.py').write_text('ALPHA = 2\n')
    assert execution.close_objection(ticket_id, content_tree(str(repo))) is None
