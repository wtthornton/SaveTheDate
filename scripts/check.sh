#!/usr/bin/env bash
# The gate, as one command.
#
#   scripts/check.sh                         the whole gate on the checked-out tree:
#                                            ruff, mypy, the migration round trip, pytest
#   scripts/check.sh --tests <test file>...  ruff, mypy and only those test files
#   scripts/check.sh --static                ruff and mypy only, for a story with no
#                                            test files; touches no database
#
# Run scripts/install.sh once in a new worktree first.
#
# Every step that touches a database uses TEST_DATABASE_URL, and scripts/check_db.py
# refuses any database whose name does not end in _test. DATABASE_URL is overwritten
# with it, because its default is the DEVELOPMENT database and `alembic downgrade base`
# drops every table.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$ROOT"

usage() {
    echo "usage: scripts/check.sh [--static | --tests <test file>...]" >&2
    exit 2
}

fail() {
    echo "check.sh: $*" >&2
    exit 1
}

step() {
    echo "==> $*"
    "$@"
}

files=()
static=""
if [[ $# == 1 && $1 == --static ]]; then
    static=yes
elif (($#)); then
    [[ $1 == --tests ]] || usage
    shift
    (($#)) || usage
    for file in "$@"; do
        # A directory or an option here would run far more than the story's tests.
        [[ -f $file ]] || fail "not a test file: $file"
        resolved="$(realpath -- "$file")"
        [[ $resolved == "$ROOT"/tests/* && ${resolved##*/} == test_*.py ]] ||
            fail "not a test file under tests/: $file"
        files+=("$resolved")
    done
fi

[[ -x .venv/bin/python ]] || fail "no .venv in $ROOT; run scripts/install.sh"
export PATH="$ROOT/.venv/bin:$PATH"

# The same default as tests/conftest.py, and a test holds the two together.
export TEST_DATABASE_URL="${TEST_DATABASE_URL:-postgresql+psycopg://savethedate:savethedate@localhost:5434/savethedate_test}"
export DATABASE_URL="$TEST_DATABASE_URL"
# libpq would connect here instead of to the host in the URL that was just checked.
unset PGHOSTADDR

target="$(python scripts/check_db.py guard)"
read -r port database <<<"$target"

if commit="$(git rev-parse HEAD 2>/dev/null)"; then
    echo "check.sh: commit $commit"
    [[ -z "$(git status --porcelain)" ]] || echo "check.sh: with uncommitted changes"
fi

step ruff check .
step ruff format --check .
step mypy app migrations scripts tests
if [[ -n $static ]]; then
    echo "check.sh: passed (static only, no tests)"
    exit 0
fi

if ! python scripts/check_db.py probe; then
    [[ $port == 5434 ]] || fail "no test database on port $port"
    # `-p savethedate` is the main checkout's project. Without it a worktree would get a
    # project named after its own folder, with a new volume, fighting for port 5434.
    # `--no-recreate` leaves an existing container, and the development data, as it is.
    step docker compose -p savethedate -f "$ROOT/docker-compose.yml" \
        up -d --no-recreate --wait --wait-timeout 90 db ||
        fail "could not start the test Postgres (docker compose, host port 5434)"
    python scripts/check_db.py probe || fail "Postgres is up but $database cannot be reached. \
If it does not exist, create it once: docker compose -p savethedate exec db createdb -U savethedate $database"
fi

# One test database for every worktree, and each run drops its schema: one at a time.
# The kernel releases the lock when the run ends, however it ends.
exec 9>"/tmp/savethedate-check-$port-$database.lock"
flock -w "${CHECK_LOCK_WAIT:-900}" 9 ||
    fail "another check still holds $database after ${CHECK_LOCK_WAIT:-900}s"

if ((${#files[@]})); then
    step pytest -q "${files[@]}"
else
    step python scripts/check_db.py reset
    step alembic upgrade head
    step alembic downgrade base
    step alembic upgrade head
    step pytest -q
fi
echo "check.sh: passed"
