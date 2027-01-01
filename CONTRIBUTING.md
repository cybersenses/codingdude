# Contributing to CodingDude

CodingDude is open source under [AGPL-3.0-or-later](LICENSE) —
contributions are welcome. Before your first pull request, please sign
the [CLA](CLA.md).

## Ways to contribute

- **Bugs**: open an issue with reproduction steps and environment details.
- **Features**: open an issue first describing the use case before
  writing code.
- **Skills / prompts**: improvements to `skills/` and personas are as
  valuable as code changes.
- **Docs**: README, `docs/adr/`, and CONTEXT.md fixes always welcome.

Questions and setup help go to the [community Discord](https://discord.gg/UA73mmfb)
(`#help` forum) — support happens in public. Security issues go to
security@cyberflex.io per [SECURITY.md](SECURITY.md), never to issues.

## Development setup

```bash
uv sync
gates.bat                  # ruff + mypy + full suite: the same commands CI runs
gates.bat tests/test_x.py  # the iteration loop: same lint, only the tests that matter
```

`gates.bat` is the single definition of the gates. Don't restate the commands
elsewhere, because the copies drift: this file said `src tests`, `gates.bat`
said `src tests tools`, and CI said `src tests bench.py`, so a `bench.py` edit
passed every local gate and failed CI. `tests/test_gates_parity.py` now pins
the target set and fails if any of these files restates it differently.

The full suite runs on 4 worker processes (pytest-xdist); `PYTEST_WORKERS` — or
the GitHub repository variable of the same name — changes that number. Named
paths run serially in one process: `gates.bat tests/test_x.py` spawns no
workers.

Iterate with `gates.bat <changed tests>`; keep the full suite for the pre-push
check or leave it to CI, which runs the identical commands. Every test carries
a 180s bound, so a wedged test names itself in three minutes instead of
burning the job's 30-minute cap.

Frontend (`frontend/`): `npm run lint`, `npm test` (vitest), and
`npm run build` must all be clean — CI enforces all three.

## Ground rules

1. **Tests with behavior changes.** New or changed behavior ships with
   tests at the existing seams (`tests/` mirrors module layout).
2. **Gates green.** `pytest`, `ruff`, and `mypy` must pass; frontend
   changes must lint, pass vitest, and build.
3. **Match the codebase style.** Guard clauses, early returns, flat
   logic; see `CONTEXT.md` for domain vocabulary.
4. **Commits**: imperative subject line, ticket number when applicable
   (`R51 #214: ...`).
5. **No secrets.** Never commit API keys; config lives in
   `~/.codingdude/config.toml` or environment variables.
6. **Copyright headers** (`Copyright (C) 2025 Cyberflex`) are added by
   maintainers when new files land.
7. **Review before you push.** Every change gets a two-axis code review
   *before* it is pushed — Standards (does it follow this repo's rules) and
   Spec (does it do what the ticket asked). Fix or explicitly waive what the
   review finds, then record it with `record_review(standards=..., spec=...)`.
   The record is content-addressed: editing the diff afterwards voids it, so
   the review always describes what is actually published. `git push` refuses
   to run without a matching record (`src/codingdude/review_gate.py`).
   Post-push review still happens, but as a **failsafe** for what a local
   review cannot see — integration issues, CI-only signals, cross-branch
   regressions — never as the review itself.

   What the gate does and does not prove: it proves a review was recorded with
   both axes named, and that the pushed diff is the one reviewed. It cannot
   prove the review was any good — that stays a human judgement. It does now
   check the class a reviewer keeps bouncing: `record_review` runs the R62
   failure-mode checker over both axes, so a claim like "the poll error can
   never be missed" is refused until it names the command that demonstrated it
   (`[probe: <command>]`) or says "not yet verified".

8. **Commit messages pass the claim gate.** `.githooks/commit-msg` runs
   `tools/claim_check.py --message-file` on every commit. Activate it once per
   clone: `git config core.hooksPath .githooks`. It calls the repo's `.venv`
   python directly — not `uv run`, which syncs the environment — and warns,
   then fails open, when no virtualenv exists.

## Pull requests

`main` is protected: every change lands as a squash-merged PR,
maintainers included. One logical change per PR, described in terms of
the ticket/issue it closes.

1. Branch from `main` — `feat/<slug>`, `fix/<slug>`, or `docs/<slug>`.
2. Open the PR with a filled-in template; the PR title becomes the
   squash commit subject, so keep it imperative and specific.
3. **Evidence in the body**: the gates you actually ran, with counts
   (pytest N passed, vitest N/N, lint clean, build ok). "Should pass"
   is not evidence.
4. Wait for CI: the `test` and `frontend` jobs are required checks;
   `bench` is advisory.
5. Address review. Maintainers aim to respond within a week.

After merge: the PR is squash-merged and its branch deleted. A
maintainer adds the CHANGELOG entry under `## Unreleased` and handles
the release train (semver, tags — see `docs/GITHUB-STRATEGY.md`).

