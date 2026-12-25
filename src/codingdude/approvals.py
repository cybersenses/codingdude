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
"""Approval tiers (per the spec's static table): auto / gated+pattern / always-gated.

- APPROVED: reads, searches, in-Workdir edits, local git reads, and benign shell
  utilities — runs without asking.
- NEEDS_GATE: ordinary shell commands. One approval can cover the rest of the
  Session via a Pattern Approval (leading-token, or a multi-token family such
  as `npm test`).
- DENIED: remote mutations and destructive operations. Never unlocked by a
  pattern — only by `--yolo` (the explicit full-off switch, ADR-0003).
"""

import re
from dataclasses import dataclass, field

APPROVED = 'approved'
NEEDS_GATE = 'needs_gate'
DENIED = 'denied'

#: The one Pattern Approval that unlocks `apply_delegation` (R111 DE-5 / #482,
#: ADR #211, tech design #8 §3.5). It is the apply operation itself, never a
#: class of shell writes, so approving an apply grants no shell command and no
#: `edit_file` — `decide` never reads this string, and the edit/shell gates
#: never read `decide_apply`.
APPLY_PATTERN = 'apply_delegation'

# Commands that run without a gate: read-only / dev-loop conveniences.
# NOTE: `find` is deliberately NOT here — `find -delete` / `-exec` are
# destructive (self-review C1). `git branch` creation is gated (story 19).
AUTO_SHELL = re.compile(
    r'^(ls|dir|cat|head|tail|pwd|echo|which|where|tree|wc|file|stat|'
    r'git (status|log|diff|show)|node --version|python --version)\b'
)

# The always-gated tier: remote mutations and destructive operations.
ALWAYS_GATED = re.compile(
    r'^(git (push|remote|clean|reset --hard)|gh (pr|repo|release|api|run)'
    r'|npm (publish|unpublish|access|deprecate)|pip (upload|publish)'
    r'|docker (push|rm|rmi)|rm |rmdir|del |rd |remove-item|mv |move '
    r'|format |shutdown|taskkill|find .*(-delete|-exec|-ok)|chmod |chown )'
    r'|(^|[;&|]\s*)sudo\b'
    r'|curl .+(-T|--upload|-d|--data|-X ?(POST|PUT|DELETE))'
    r'|wget .+(--post-file|--method)',
    re.IGNORECASE,
)

# Binaries that execute arbitrary code from their own arguments: a Pattern
# Approval for these covers the EXACT command only, never the bare binary.
# (self-review C1: approving `python -m pytest` must not unlock `python -c ...`.)
INTERPRETERS = frozenset({
    'python', 'python3', 'py', 'node', 'nodejs', 'deno', 'bun', 'npx', 'pnpx',
    'bash', 'sh', 'zsh', 'fish', 'pwsh', 'powershell', 'cmd', 'ruby', 'perl',
    'php', 'osascript', 'env', 'uv', 'uvx', 'pipx', 'pythonw',
})

# Binaries whose leading token alone is too broad; the pattern is the first two
# tokens (`npm test`, not `npm`). (self-review C2.)
MULTI_TOKEN_BINARIES = frozenset({
    'npm', 'pnpm', 'yarn', 'pip', 'pip3', 'docker', 'docker-compose', 'kubectl',
    'git', 'poetry', 'cargo', 'go', 'dotnet', 'az', 'aws', 'gcloud', 'make',
})

# Heuristic for commands reaching outside the Workdir (home dirs, parent dirs,
# absolute paths). Best-effort by nature — the file tools are the hard boundary.
OUTSIDE_WORKDIR = re.compile(
    r'(\.\.[\\/]|~[\\/]|(?:[A-Za-z]:)[\\/]'
    r'|/(?:home|Users|etc|var|tmp|root|opt|usr|bin|sbin|proc|sys|dev)/)',
    re.IGNORECASE,
)

DEFAULT_ALLOWED_BINARIES = {
    'ls', 'dir', 'cat', 'head', 'tail', 'pwd', 'echo', 'which', 'where',
    'tree', 'wc', 'file', 'stat', 'grep', 'rg', 'diff', 'sort', 'uniq',
    'pytest', 'python', 'python3', 'node', 'git', 'gh', 'ruff', 'mypy',
}


@dataclass
class ApprovalPolicy:
    """Session-scoped approval state. Thread-safe enough for one run at a time.

    `ask`, when set, is an async callable(command) -> 'approve' | 'pattern' |
    'deny'. Interactive frontends set it: a gate waits for the user's answer.
    Without it (headless), gates abort the run per ADR-0003.

    `allowed_binaries`: deny-by-default gate for unknown leading tokens — a
    command whose binary is not on this list (nor pattern-approved) is gated
    even if it would otherwise look read-only.

    DE-6 (#300): `mode` is the long-run work mode, DERIVED from the run
    request by the engine — None for ordinary runs (the matrix below is
    byte-identical to pre-#300 behavior), 'assisted' auto-approves
    NEEDS_GATE except the always-gated tier (decision #101), 'unattended'
    is full-off approval semantics. `--yolo` stays the separate
    approval-policy switch (decision #100: the two are distinct
    instruments). `publish_authorized` gates the publish cycle: pre-set
    from the flag in unattended, set by the ONE convergence gate card in
    assisted; the git toolset consults it for codingdude/longrun-* pushes
    only.
    """

    yolo: bool = False
    mode: str | None = None
    patterns: set[str] = field(default_factory=set)
    ask: object | None = None
    on_pattern: object | None = None  # callable(pattern) — engine persists it
    ask_user: object | None = None  # interactive form asker (ASK_USER / ask_user tool)
    allowed_binaries: set[str] = field(default_factory=lambda: set(DEFAULT_ALLOWED_BINARIES))
    publish_authorized: bool = False

    def approve_pattern(self, pattern: str) -> None:
        self.patterns.add(pattern)

    def decide(self, command: str) -> str:
        if self.yolo:
            return APPROVED
        if self.mode == 'unattended':
            # DE-6: full-off approval semantics — same outcome as yolo,
            # but from the work-mode switch (decision #100 keeps them
            # conceptually distinct instruments).
            return APPROVED
        stripped = command.strip()
        if not stripped:
            return NEEDS_GATE
        if ALWAYS_GATED.match(stripped) or OUTSIDE_WORKDIR.search(stripped):
            return DENIED
        base = stripped.split()[0]
        # Multi-token pattern families: `npm test` approves `npm test ...`
        # but never `npm publish` (self-review C2). `APPLY_PATTERN` is not a
        # shell pattern: an approved apply must unlock no command (DE-5).
        if any(stripped == p or stripped.startswith(p + ' ')
               for p in self.patterns if p != APPLY_PATTERN):
            return APPROVED
        if AUTO_SHELL.match(stripped) and base in self.allowed_binaries:
            return APPROVED
        if self.mode == 'assisted':
            # DE-6: NEEDS_GATE auto-approves; the always-gated tier never
            # reaches here (it returned DENIED above) — decision #101.
            return APPROVED
        return NEEDS_GATE

    def decide_apply(self) -> str:
        """The tier for `apply_delegation` (R111 DE-5, ADR #211).

        Gated on first use in a Session, then unlocked for the rest of it by
        the one `APPLY_PATTERN` Pattern Approval — the shape
        `python -m pytest` follows, chosen over always-gated (a card per
        application makes a four-specialist consolidation four prompts) and
        over auto-approval (a write into the workdir whose author is not this
        agent). `--yolo` and the unattended mode keep their full-off semantics;
        `assisted` auto-approves NEEDS_GATE like every other gate.

        A refusal no tier can unlock — a `forbidden` path, a scope violation,
        a collision, a patch that does not apply — is decided in `apply.py`
        BEFORE this is consulted, so `--yolo` cannot apply a forbidden patch.
        """
        if self.yolo or self.mode == 'unattended':
            return APPROVED
        if APPLY_PATTERN in self.patterns:
            return APPROVED
        if self.mode == 'assisted':
            return APPROVED
        return NEEDS_GATE

    def pattern_for(self, command: str) -> str:
        """The Pattern Approval a user implicitly grants by approving this command.

        Tiered by breadth, narrowest first:
        - Interpreter/host binaries (python/node/bash/...) → the EXACT command,
          so approving `python -m pytest` never unlocks `python -c "<code>"`
          (self-review C1).
        - Multi-token command families (npm/pip/git/...) → the first two tokens,
          so approving `npm test` never unlocks `npm publish` (self-review C2).
        - Otherwise → the leading token (e.g. `pytest`).
        """
        tokens = command.strip().split()
        if not tokens:
            return ''
        base = tokens[0]
        if base in INTERPRETERS:
            return command.strip()
        if base in MULTI_TOKEN_BINARIES and len(tokens) > 1:
            return ' '.join(tokens[:2])
        return base


# Default binaries considered safe to gate-approve as reads. Anything outside
# this set NEEDS_GATE the first time; the user can then approve the pattern.
