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
"""What ruff finds in a subagent's change and did not find before it (R111).

A subagent was told to run the project's checks and often did not. This asks no
model: the same files, before and after, and only what is new counts, so a
subagent never has to tidy code it was not asked about.
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

logger = logging.getLogger(__name__)

#: How many findings one message carries.
MAX_SHOWN = 20


def _configured(root: Path) -> bool:
    """Does this project use ruff? Its rules are never forced on one that does not."""
    if any((root / name).is_file() for name in ('ruff.toml', '.ruff.toml')):
        return True
    try:
        return '[tool.ruff' in (root / 'pyproject.toml').read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        return False


def _ruff(root: Path, exe: str, args: Sequence[str], source: bytes | None = None) -> list[dict]:
    from .tools import scrubbed_env

    out = subprocess.run(
        [exe, 'check', '--output-format=json', '--no-cache', '--force-exclude', *args],
        cwd=root, input=source, capture_output=True, timeout=60, env=scrubbed_env())
    if out.returncode not in (0, 1):
        raise ValueError(out.stderr.decode('utf-8', 'replace').strip()[-300:])
    return json.loads(out.stdout or b'[]')


def new_findings(root: Path, base: str, files: Sequence[str]) -> list[str] | None:
    """`path:line CODE message` for each finding the change since `base` added.

    None when there was nothing to check it with, which is not a clean bill.
    """
    from .sandbox import _venv_bin

    names = [name for name in files if name.endswith('.py') and (root / name).is_file()]
    if not names or not _configured(root):
        return None
    # The project's own version first: another one may know other rules.
    exe = (shutil.which('ruff', path=str(_venv_bin(root)))
           or shutil.which('ruff')
           or shutil.which('ruff', path=str(Path(sys.executable).parent)))
    if exe is None:
        return None
    found: list[str] = []
    try:
        for name in names:
            now = _ruff(root, exe, ['--', name])
            if not now:
                continue
            old = subprocess.run(['git', 'show', f'{base}:{name}'], cwd=root,
                                 capture_output=True, timeout=30)
            known = Counter(
                (f['code'], f['message'])
                for f in (_ruff(root, exe, ['--stdin-filename', name, '-'], old.stdout)
                          if old.returncode == 0 else []))
            for f in now:
                if known[f['code'], f['message']] > 0:
                    known[f['code'], f['message']] -= 1
                    continue
                found.append(f"{name}:{f['location']['row']} "
                             f"{f['code'] or 'syntax'} {f['message']}")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        logger.warning('ruff did not check the subagent\'s change: %s', exc)
        return None
    return found
