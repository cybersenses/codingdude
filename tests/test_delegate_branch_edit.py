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
"""A delegate told to use branch X edits a file that exists only on X."""
import re

from fleet import Fleet, git, make_repo, scripted
from pydantic_ai.messages import (
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)


def editor(*calls):
    """A child that makes these tool calls in turn, then says what came back."""
    def fn(messages, info):
        back = [str(p.content) for m in messages for p in m.parts
                if isinstance(p, ToolReturnPart | RetryPromptPart)]
        if len(back) < len(calls):
            name, args = calls[len(back)]
            return ModelResponse(parts=[ToolCallPart(tool_name=name, args=args)])
        return ModelResponse(parts=[TextPart(content='SAID ' + ' | '.join(back))])

    return scripted(fn)


async def test_a_delegate_edits_a_file_that_exists_only_on_the_branch(tmp_path):
    repo = make_repo(tmp_path)
    default = git(repo, 'rev-parse', '--abbrev-ref', 'HEAD').strip()
    git(repo, 'checkout', '-b', 'feature')
    (repo / 'only_on_feature.txt').write_text('original\n')
    git(repo, 'add', 'only_on_feature.txt')
    git(repo, 'commit', '-qm', 'add only_on_feature')
    git(repo, 'checkout', default)

    fleet = Fleet(repo, model=editor(
        ('edit_file', {'path': 'only_on_feature.txt',
                       'old_text': 'original', 'new_text': 'updated'})))
    text = await fleet.tools['delegate'].function(
        fleet.ctx, 'edit only_on_feature', write=True, branch='feature',
        files_in_scope=['only_on_feature.txt'], acceptance='git diff --stat')

    assert re.search(r'tree: branch feature at', text)
    wt = repo / '.codingdude-worktrees' / 'feature'
    assert (wt / 'only_on_feature.txt').read_text() == 'updated\n'
    assert not (repo / 'only_on_feature.txt').exists()
