# CodingDude — a personal coding agent.
# Copyright (C) 2025 Cyberflex (https://www.cyberflex.io)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""#520: a text-mode write in a child's shell must not turn a LF file CRLF.

A coder job came back with `@@ -1,756 +1,766 @@` for a file it changed by ten
lines: the child wrote the file through its own shell on Windows, which
converted every LF to CRLF, and `git diff` reported every line replaced.
`_restore_base_endings` puts the base file's endings back before the diff.
"""
import subprocess  # nosec B404 - test fixture spawns git only, argv list
from pathlib import Path

from codingdude.tools import _restore_base_endings, _worktree_patch


def _git(workdir: Path, *args: str) -> str:
    return subprocess.run(  # nosec B603 B607 - fixed argv, no shell
        ['git', *args], cwd=workdir, capture_output=True, text=True,
        check=True,
    ).stdout


def _init(repo: Path) -> None:
    """A fresh repo with `core.autocrlf` off, like the project's own repo.

    The machine's global `core.autocrlf=true` would rewrite the fixtures'
    bytes on `git add`, so the endings under test would never be stored.
    """
    repo.mkdir()
    _git(repo, 'init', '-q')
    _git(repo, 'config', 'core.autocrlf', 'false')


def _repo(tmp_path: Path) -> tuple[Path, str]:
    """A git repo with one LF file committed; returns (repo, base sha)."""
    repo = tmp_path / 'project'
    _init(repo)
    body = ''.join(f'line {i}\n' for i in range(20))
    # bytes, not write_text: on Windows the text mode would make it CRLF and
    # the fixture could never hold the LF file this test is about
    (repo / 'a.py').write_bytes(body.encode('utf-8'))
    _git(repo, '-c', 'user.email=t@t', '-c', 'user.name=t', 'add', '-A')
    _git(repo, '-c', 'user.email=t@t', '-c', 'user.name=t', 'commit',
         '-qm', 'init')
    return repo, _git(repo, 'rev-parse', 'HEAD').strip()


def _crlf(text: str) -> bytes:
    """What a Windows text-mode write produces: every LF becomes CRLF."""
    return text.replace('\n', '\r\n').encode('utf-8')


async def test_a_wholesale_crlf_rewrite_comes_back_as_the_small_change(tmp_path):
    repo, base = _repo(tmp_path)
    body = (repo / 'a.py').read_bytes().decode('utf-8')
    # the child's whole-file rewrite: same content, plus one line, CRLF
    (repo / 'a.py').write_bytes(_crlf(body.replace('line 10\n',
                                                   'line 10\nADDED\n')))

    repaired = await _restore_base_endings(repo, base)

    assert repaired == ['a.py']
    assert b'\r' not in (repo / 'a.py').read_bytes()
    patch = await _worktree_patch(repo, base)
    added = [line for line in patch.splitlines() if line.startswith('+')
             and not line.startswith('+++')]
    removed = [line for line in patch.splitlines() if line.startswith('-')
               and not line.startswith('---')]
    assert added == ['+ADDED']
    assert removed == []


async def test_a_base_that_already_carried_cr_is_left_alone(tmp_path):
    """A file whose base has CR endings is not a text-mode rewrite."""
    repo = tmp_path / 'project'
    _init(repo)
    (repo / 'a.py').write_bytes(b'one\r\ntwo\r\n')
    _git(repo, '-c', 'user.email=t@t', '-c', 'user.name=t', 'add', '-A')
    _git(repo, '-c', 'user.email=t@t', '-c', 'user.name=t', 'commit',
         '-qm', 'init')
    base = _git(repo, 'rev-parse', 'HEAD').strip()
    (repo / 'a.py').write_bytes(b'one\r\ntwo\r\nthree\r\n')

    assert await _restore_base_endings(repo, base) == []
    assert (repo / 'a.py').read_bytes() == b'one\r\ntwo\r\nthree\r\n'


async def test_a_new_file_written_with_crlf_is_left_alone(tmp_path):
    """No base blob to compare with, so there is nothing to repair."""
    repo, base = _repo(tmp_path)
    (repo / 'new.py').write_bytes(_crlf('x = 1\ny = 2\n'))

    assert await _restore_base_endings(repo, base) == []
    assert (repo / 'new.py').read_bytes() == _crlf('x = 1\ny = 2\n')


async def test_a_mixed_ending_file_is_left_alone(tmp_path):
    """Mixed endings in the copy mean someone meant them; do not touch it."""
    repo, base = _repo(tmp_path)
    (repo / 'a.py').write_bytes(b'line 0\r\nline 1\n')

    assert await _restore_base_endings(repo, base) == []
    assert (repo / 'a.py').read_bytes() == b'line 0\r\nline 1\n'
