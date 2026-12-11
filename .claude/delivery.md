# SaveTheDate delivery facts. It has no run-epic today. A trailing comment names the file on origin/main and a phrase in it.

## Project
project-name: SaveTheDate  # .claude/CLAUDE.md "# SaveTheDate"

## Tracker
tracker-project: TAP / SaveTheDate (P-TAP-24)  # .claude/CLAUDE.md "Linear: team TAP, project SaveTheDate (P-TAP-24)"
hold-label: none  # .claude/CLAUDE.md "This project uses no hold label."

## Checks
# The project says it has none, so the value is none, not UNKNOWN.
lockfile: none  # README.md "**No dependency lockfile.**"
install-command: scripts/install.sh  # scripts/install.sh "its own .venv, the dev dependencies"
story-checks: scripts/check.sh --static; scripts/check.sh --tests <files>  # scripts/check.sh "ruff and mypy only, for a story with no"; scripts/check.sh "ruff, mypy and only those test files"
exact-merge-checks: scripts/check.sh  # scripts/check.sh "the whole gate on the checked-out tree"; docs/RUNBOOK.md "green full check"
exact-merge-heavy: yes  # .claude/CLAUDE.md "is a heavy job"
# No test reads a Markdown file.
docs-only-globs: *.md
full-check-command: scripts/check.sh  # scripts/check.sh "the whole gate on the checked-out tree"; .claude/CLAUDE.md "Gate: `scripts/check.sh`"

## Merge
merge-command: gh pr merge <n> --merge --match-head-commit <H>  # .claude/CLAUDE.md "merge with a merge commit pinned to the head that was checked"

## write-epic
# SaveTheDate has no write-epic copy, no docs/agents/ file, no glossary and no decision-record directory (docs/ holds RUNBOOK.md only).
# Ignored while hold-label is none and no hold-command is set.
hold-criteria: none
story-rules: read .claude/CLAUDE.md "Run the up→down→up round trip against the test DB"; after any change under `app/*.py` a story runs `scripts/review-instance.sh reload` on the review instance, not `up`, because the instance imports Python once and keeps serving the old module, while `reload` keeps the port and every invite token; a story that changes a page looks at the screenshots that `tests/test_visual.py` writes to `tests/screenshots/` at 390px and 1440px, because no non-visual test notices a missing breakpoint or an empty hero  # .claude/CLAUDE.md "**`reload` after any change under `app/*.py`.**"; .claude/CLAUDE.md "restarts on the same port, so the URL and every invite token survive"; .claude/CLAUDE.md "Look at them."; .claude/CLAUDE.md "No non-visual test noticed"; .claude/CLAUDE.md "drives Chromium at 390px and 1440px"
owner-steps: read docs/RUNBOOK.md "**Bill keeps:** passwords and codes"
other-repos: UNKNOWN
# Nobody logs in to it13 to deploy: a signed release tag pushed from nlt-dev and a timer on it13 do it. The development database is local Compose on host port 5434.
hosts: development=nlt-dev; production=it13  # docs/RUNBOOK.md "Nobody logs in to it13 to run `scripts/prod.sh deploy`"; docs/RUNBOOK.md "All of it happens on nlt-dev"; README.md "`~/srv/savethedate` on it13"
research-limits: UNKNOWN
read-first: UNKNOWN
glossary-file: UNKNOWN
decision-record-dir: UNKNOWN
# page-paths: .claude/CLAUDE.md says the pages are server-rendered Jinja2, but no file names the template directory as a page path or names a usability reference.
page-paths: UNKNOWN
business-number: UNKNOWN
hard-tier-extra: UNKNOWN
epic-review-rules: UNKNOWN
epic-milestone: UNKNOWN
sizing: UNKNOWN
