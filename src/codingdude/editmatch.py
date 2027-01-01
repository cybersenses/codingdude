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
"""R27 #54: aider-style layered search/replace matching for edit_file.

Strategies, in order (ported from aider's editblock_coder, adapted):
  1. exact line-tuple match (must be unique)
  2. whitespace-flexible match (uniform leading-indent difference is fixed)
  3. spurious leading blank line in SEARCH tolerated
  4. `...` elision (model elides unchanged code)
Aider's fuzzy edit-distance fallback is deliberately NOT ported (aider itself
disabled it). No match, or an ambiguous one, returns None — the caller decides
how to report it.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher

__all__ = ['replace_most_similar_chunk', 'find_similar_lines']

_SIMILAR_THRESHOLD = 0.6


def _split_lf(text: str) -> list[str]:
    return text.replace('\r\n', '\n').splitlines(keepends=True)


def _has_crlf(text: str) -> bool:
    return '\r\n' in text


def _split_raw(text: str) -> list[str]:
    """Split on LF only, keeping every line's own ending (\r\n, \n, or none)."""
    return re.findall(r'[^\n]*\n|[^\n]+', text)


def _strip_eol(line: str) -> tuple[str, str]:
    if line.endswith('\r\n'):
        return line[:-2], '\r\n'
    if line.endswith('\n'):
        return line[:-1], '\n'
    if line.endswith('\r'):
        return line[:-1], '\r'
    return line, ''


def _restore_endings(original: str, result_lf: str) -> str:
    """Map an LF-normalised result back onto the original file's line endings.

    Lines that are unchanged in `result_lf` keep their own original ending
    byte for byte, so a mixed-ending file stays mixed; new/replaced lines take
    the ending of the line they replace or the nearest surrounding line. A
    file that did not end with a newline still does not.
    """
    orig_raw = _split_raw(original)
    res_raw = _split_raw(result_lf)
    orig_parts = [_strip_eol(line) for line in orig_raw]
    orig_contents = [content for content, _ in orig_parts]
    orig_eols = [eol for _, eol in orig_parts]
    res_contents = [_strip_eol(line)[0] for line in res_raw]

    def fallback_eol() -> str:
        for eol in orig_eols:
            if eol:
                return eol
        return '\n'

    def anchor_eol(i1: int, i2: int) -> str:
        if i1 < i2 and orig_eols[i1]:
            return orig_eols[i1]
        if i1 > 0 and orig_eols[i1 - 1]:
            return orig_eols[i1 - 1]
        if i2 < len(orig_eols) and orig_eols[i2]:
            return orig_eols[i2]
        return fallback_eol()

    out: list[list[str]] = []
    matcher = SequenceMatcher(
        None, orig_contents, res_contents, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == 'equal':
            for k in range(i2 - i1):
                out.append([orig_contents[i1 + k], orig_eols[i1 + k]])
        elif tag in ('replace', 'insert'):
            block_anchor = anchor_eol(i1, i2)
            for k in range(j2 - j1):
                if tag == 'replace' and k < (i2 - i1) and orig_eols[i1 + k]:
                    eol = orig_eols[i1 + k]
                else:
                    eol = block_anchor
                out.append([res_contents[j1 + k], eol])
        # 'delete': the lines are gone, nothing to emit

    if out and orig_eols and orig_eols[-1] == '':
        out[-1][1] = ''  # original had no trailing newline; keep it that way
    for idx in range(len(out) - 1):
        if out[idx][1] == '':
            out[idx][1] = out[idx + 1][1] or '\n'
    return ''.join(content + eol for content, eol in out)


def adapt_newlines(new_text: str, anchor_eol: str | None) -> str:
    """Give `new_text`'s line endings the ending of the lines around it."""
    if not anchor_eol:
        return new_text
    normalized = new_text.replace('\r\n', '\n').replace('\r', '\n')
    return normalized.replace('\n', anchor_eol)


def anchor_ending(text: str, start: int, length: int) -> str | None:
    """The line ending around `text[start:start+length]`, or None if none exists."""
    match = text[start:start + length]
    m = re.search(r'\r\n|\n', match)
    if m:
        return m.group(0)
    after = text[start + length:]
    m = re.search(r'\r\n|\n', after)
    if m:
        return m.group(0)
    before = text[:start]
    endings = re.findall(r'\r\n|\n', before)
    return endings[-1] if endings else None



def _count_tuple_matches(whole_lines: list[str], part_lines: list[str]) -> int:
    part_tup = tuple(part_lines)
    part_len = len(part_lines)
    return sum(
        1
        for i in range(len(whole_lines) - part_len + 1)
        if tuple(whole_lines[i : i + part_len]) == part_tup
    )


def _match_but_for_leading_whitespace(
    whole_lines: list[str], part_lines: list[str]
) -> str | None:
    """Return the common indent to add, or None if these lines don't match
    apart from a uniform leading-whitespace difference."""
    if not all(
        whole_lines[i].lstrip() == part_lines[i].lstrip()
        for i in range(len(part_lines))
    ):
        return None
    offsets = {
        whole_lines[i][: len(whole_lines[i]) - len(part_lines[i])]
        for i in range(len(part_lines))
        if part_lines[i].strip()
    }
    if len(offsets) != 1:
        return None
    return offsets.pop()


def _whitespace_flexible(
    whole_lines: list[str], part_lines: list[str], replace_lines: list[str]
) -> str | None:
    """Match ignoring leading whitespace; re-indent the replacement to fit."""
    # Outdent part and replace by the largest shared indent.
    leading = [len(p) - len(p.lstrip()) for p in part_lines if p.strip()] + [
        len(r) - len(r.lstrip()) for r in replace_lines if r.strip()
    ]
    if leading:
        num_leading = min(leading)
        if num_leading:
            part_lines = [p[num_leading:] if p.strip() else p for p in part_lines]
            replace_lines = [r[num_leading:] if r.strip() else r for r in replace_lines]

    n = len(part_lines)
    hits: list[tuple[int, str]] = []
    for i in range(len(whole_lines) - n + 1):
        add = _match_but_for_leading_whitespace(whole_lines[i : i + n], part_lines)
        if add is not None:
            hits.append((i, add))
    if len(hits) > 1:
        return None  # ambiguous — caller must not guess
    if not hits:
        return None
    i, add = hits[0]
    new_replace = [add + r if r.strip() else r for r in replace_lines]
    return ''.join(whole_lines[:i] + new_replace + whole_lines[i + n :])


def _try_dotdotdots(
    whole: str, part: str, replace: str
) -> str | None:
    """Handle SEARCH/REPLACE blocks that elide code with `...` lines."""
    part_pieces = _split_on_dots(whole, part)
    replace_pieces = _split_on_dots(whole, replace)
    if len(part_pieces) != len(replace_pieces):
        return None
    if len(part_pieces) == 1:
        return None  # no dots — not this strategy
    # Literal separator pieces must agree between SEARCH and REPLACE.
    if any(
        part_pieces[i] != replace_pieces[i] for i in range(0, len(part_pieces), 2)
    ):
        return None
    result = whole
    for p, r in zip(part_pieces[1::2], replace_pieces[1::2], strict=False):
        if not p and not r:
            continue
        count = result.count(p)
        if count != 1:
            return None
        result = result.replace(p, r, 1)
    return result


def _split_on_dots(whole: str, text: str) -> list[str]:
    """Split `text` on `...` lines, keeping separators at even indices and
    content chunks at odd ones (leading empty string first)."""
    pieces: list[str] = ['']
    buf: list[str] = []
    for line in text.replace('\r\n', '\n').splitlines(keepends=True):
        if re.match(r'^\s*\.\.\.\n$', line):
            pieces.append(''.join(buf))
            buf = []
            pieces.append(line)
        else:
            buf.append(line)
    pieces.append(''.join(buf))
    return pieces


def replace_most_similar_chunk(whole: str, part: str, replace: str) -> str | None:
    """Best-effort locate `part` in `whole` and swap in `replace`.

    Returns the full updated file text, or None if the part cannot be matched
    unambiguously by any strategy. Every line outside the matched block keeps
    its own original ending (mixed CRLF/LF files included); new lines take the
    ending of the lines around them.
    """
    if not part.strip():
        return None
    whole_lf = whole.replace('\r\n', '\n')
    if not whole_lf.endswith('\n'):
        whole_lf += '\n'
    part_lf = part.replace('\r\n', '\n')
    replace_lf = replace.replace('\r\n', '\n')
    if not part_lf.endswith('\n'):
        part_lf += '\n'
    if not replace_lf.endswith('\n'):
        replace_lf += '\n'

    whole_lines = whole_lf.splitlines(keepends=True)
    part_lines = part_lf.splitlines(keepends=True)
    replace_lines = replace_lf.splitlines(keepends=True)

    def done(result: str | None) -> str | None:
        return _restore_endings(whole, result) if result is not None else None

    # 1. Exact match (unique only).
    if _count_tuple_matches(whole_lines, part_lines) == 1:
        out = whole_lf.replace(part_lf, replace_lf, 1)
        return done(out)
    if _count_tuple_matches(whole_lines, part_lines) > 1:
        return None  # ambiguous

    # 2. Whitespace-flexible.
    res = _whitespace_flexible(whole_lines, part_lines, replace_lines)
    if res is not None:
        return done(res)

    # 3. Spurious leading blank line in SEARCH.
    if len(part_lines) > 2 and not part_lines[0].strip():
        trimmed = part_lines[1:]
        if _count_tuple_matches(whole_lines, trimmed) == 1:
            return done(
                whole_lf.replace(''.join(trimmed), replace_lf, 1)
            )

    # 4. `...` elision.
    try:
        res = _try_dotdotdots(whole_lf, part_lf, replace_lf)
    except ValueError:
        res = None
    if res is not None:
        return done(res)

    return None


def find_similar_lines(search: str, content: str, threshold: float = 0.6) -> str:
    """The lines in `content` most similar to `search`, for did-you-mean
    feedback (aider's find_similar_lines)."""
    search_lines = search.replace('\r\n', '\n').splitlines()
    content_lines = content.replace('\r\n', '\n').splitlines()
    if not search_lines or not content_lines:
        return ''
    best_ratio = 0.0
    best_match: list[str] = []
    best_match_i = 0
    for i in range(len(content_lines) - len(search_lines) + 1):
        chunk = content_lines[i : i + len(search_lines)]
        ratio = SequenceMatcher(
            None, '\n'.join(search_lines), '\n'.join(chunk)
        ).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_match = chunk
            best_match_i = i
    if best_ratio < threshold:
        return ''
    if best_match and best_match[0] == search_lines[0] and best_match[-1] == search_lines[-1]:
        return '\n'.join(best_match)
    n = 5
    end = min(len(content_lines), best_match_i + len(search_lines) + n)
    start = max(0, best_match_i - n)
    return '\n'.join(content_lines[start:end])
