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
"""A pattern grep cannot read goes back to the model; it does not end the run."""

import pytest
from pydantic_ai import ModelRetry

from codingdude.tools import build_toolset


def test_a_broken_pattern_is_the_models_to_correct(tmp_path):
    grep = build_toolset(tmp_path, read_only=True).tools['grep'].function
    with pytest.raises(ModelRetry, match='regular expression'):
        grep('unclosed\\')
