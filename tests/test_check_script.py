"""`scripts/check.sh` runs against a stand-in checkout whose tools only record their calls.

The real script and the real `check_db.py` are copied in, so what is tested is the
order of the steps, what stops them, and which database they are pointed at. Nothing
here runs Docker, Alembic or a second pytest.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from scripts.check_db import Refused, guard
from tests.conftest import DEFAULT_TEST_DB

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Logs "<tool> <args>" and fails when FAIL_ON is the start of that line.
STUB = """#!/usr/bin/env bash
line="$(basename "$0") $*"
echo "$line" >>"$CALLS"
echo "$DATABASE_URL" >>"$CALLS.urls"
[[ -n ${FAIL_ON:-} && $line == "$FAIL_ON"* ]] && exit 1
exit 0
"""

# `guard` is the real one. `probe` succeeds only while the file DB_UP exists.
PYTHON_STUB = """#!/usr/bin/env bash
if [[ $2 == guard ]]; then
    exec "$REAL_PYTHON" "$@"
fi
line="python $*"
echo "$line" >>"$CALLS"
[[ -n ${FAIL_ON:-} && $line == "$FAIL_ON"* ]] && exit 1
if [[ $2 == probe ]]; then
    [[ -f $DB_UP ]] || exit 1
fi
exit 0
"""

DOCKER_STUB = """#!/usr/bin/env bash
echo "docker $*" >>"$CALLS"
case $DOCKER_DOES in
    start) touch "$DB_UP" ;;
    fail) exit 1 ;;
esac
"""


class Checkout:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.calls_file = root / "calls"
        self.db_up = root / "db-up"
        self.database = f"stub_{uuid.uuid4().hex}_test"
        self.url = f"postgresql+psycopg://u:p@localhost:5434/{self.database}"
        self.lock = Path(f"/tmp/savethedate-check-5434-{self.database}.lock")

        bin_dir = root / ".venv" / "bin"
        for folder in (bin_dir, root / "scripts", root / "tests"):
            folder.mkdir(parents=True)
        for name in ("check.sh", "check_db.py", "install.sh"):
            shutil.copy(PROJECT_ROOT / "scripts" / name, root / "scripts" / name)
        for name in ("test_one.py", "test_two.py", "conftest.py"):
            (root / "tests" / name).touch()
        stubs = {name: STUB for name in ("ruff", "mypy", "alembic", "pytest", "uv", "playwright")}
        stubs |= {"python": PYTHON_STUB, "docker": DOCKER_STUB}
        for name, body in stubs.items():
            (bin_dir / name).write_text(body)
            (bin_dir / name).chmod(0o755)
        self.db_up.touch()

    def run(
        self, *args: str, script: str = "check.sh", **env: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(self.root / "scripts" / script), *args],
            env={
                # install.sh calls `uv` by name, so the stubs have to be on PATH already.
                "PATH": f"{self.root / '.venv' / 'bin'}:{os.environ['PATH']}",
                "CALLS": str(self.calls_file),
                "DB_UP": str(self.db_up),
                "DOCKER_DOES": "start",
                "REAL_PYTHON": sys.executable,
                "TEST_DATABASE_URL": self.url,
                "DATABASE_URL": "postgresql+psycopg://u:p@localhost:5434/savethedate",
                **env,
            },
            # Not the checkout: the script has to find its own root.
            cwd="/",
            capture_output=True,
            text=True,
            timeout=60,
        )

    def calls(self) -> list[str]:
        if not self.calls_file.exists():
            return []
        return self.calls_file.read_text().splitlines()


@pytest.fixture
def checkout(tmp_path: Path) -> Iterator[Checkout]:
    made = Checkout(tmp_path)
    yield made
    made.lock.unlink(missing_ok=True)


LINT = ["ruff check .", "ruff format --check .", "mypy app migrations scripts tests"]
ROUND_TRIP = [
    "python scripts/check_db.py reset",
    "alembic upgrade head",
    "alembic downgrade base",
    "alembic upgrade head",
]


@pytest.mark.parametrize(
    "url",
    [
        "",
        "not a url",
        "postgresql+psycopg://u:p@localhost:5434/savethedate",
        "postgresql+psycopg://u:p@localhost:5434/savethedate_test_old",
        "postgresql+psycopg://u:p@localhost:5434/savethedate_test?dbname=savethedate",
        "postgresql+psycopg://u:p@localhost:5434/",
        "postgresql+psycopg://u:p@db.example.com:5432/savethedate_test",
        "postgresql+psycopg://u:p@localhost:port/savethedate_test",
        "sqlite:///savethedate_test",
    ],
)
def test_guard_refuses_everything_but_a_local_test_database(url: str) -> None:
    with pytest.raises(Refused):
        guard(url)


def test_the_default_database_is_the_one_the_suite_uses() -> None:
    assert guard(DEFAULT_TEST_DB).database == "savethedate_test"
    assert f":-{DEFAULT_TEST_DB}}}" in (PROJECT_ROOT / "scripts" / "check.sh").read_text()


@pytest.mark.parametrize("args", [(), ("--tests", "tests/test_one.py")])
def test_a_development_database_stops_the_check_before_any_step(
    checkout: Checkout, args: tuple[str, ...]
) -> None:
    result = checkout.run(
        *args, TEST_DATABASE_URL="postgresql+psycopg://u:p@localhost:5434/savethedate"
    )

    assert result.returncode != 0
    assert "does not end in _test" in result.stderr
    assert checkout.calls() == []


@pytest.mark.parametrize(
    "args",
    [
        ("--fast",),
        ("tests/test_one.py",),
        ("--tests",),
        ("--static", "tests/test_one.py"),
        ("--tests", "tests"),
        ("--tests", "tests/test_missing.py"),
        ("--tests", "tests/conftest.py"),
        ("--tests", "tests/test_one.py", "-k"),
        ("--tests", "scripts/check_db.py"),
    ],
)
def test_arguments_that_are_not_understood_run_nothing(
    checkout: Checkout, args: tuple[str, ...]
) -> None:
    result = checkout.run(*args)

    assert result.returncode != 0
    assert checkout.calls() == []


def test_the_full_check_runs_every_step_on_the_test_database(checkout: Checkout) -> None:
    result = checkout.run()

    assert result.returncode == 0, result.stderr
    assert checkout.calls() == [
        *LINT,
        "python scripts/check_db.py probe",
        *ROUND_TRIP,
        "pytest -q",
    ]
    # DATABASE_URL named the development database on the way in.
    assert set(Path(f"{checkout.calls_file}.urls").read_text().splitlines()) == {checkout.url}


def test_a_story_check_runs_only_its_own_test_files(checkout: Checkout) -> None:
    result = checkout.run("--tests", "tests/test_one.py", "tests/test_two.py")

    assert result.returncode == 0, result.stderr
    assert checkout.calls() == [
        *LINT,
        "python scripts/check_db.py probe",
        f"pytest -q {checkout.root}/tests/test_one.py {checkout.root}/tests/test_two.py",
    ]


def test_a_static_check_runs_no_test_and_touches_no_database(checkout: Checkout) -> None:
    checkout.db_up.unlink()

    result = checkout.run("--static")

    assert result.returncode == 0, result.stderr
    assert checkout.calls() == LINT


@pytest.mark.parametrize(
    "failing",
    [*LINT, "python scripts/check_db.py reset", "alembic downgrade", "pytest"],
)
def test_a_failing_step_stops_the_check_and_the_next_run_is_whole(
    checkout: Checkout, failing: str
) -> None:
    result = checkout.run(FAIL_ON=failing)

    assert result.returncode != 0
    assert "passed" not in result.stdout
    assert checkout.calls()[-1].startswith(failing)

    checkout.calls_file.unlink()
    again = checkout.run()
    assert again.returncode == 0, again.stderr
    assert checkout.calls()[-5:] == [*ROUND_TRIP, "pytest -q"]


def test_a_stopped_database_is_started_in_the_main_project_without_recreating_it(
    checkout: Checkout,
) -> None:
    checkout.db_up.unlink()

    result = checkout.run()

    assert result.returncode == 0, result.stderr
    assert [call for call in checkout.calls() if call.startswith("docker")] == [
        f"docker compose -p savethedate -f {checkout.root}/docker-compose.yml "
        "up -d --no-recreate --wait --wait-timeout 90 db"
    ]


@pytest.mark.parametrize(
    ("docker_does", "message"),
    [("fail", "could not start the test Postgres"), ("nothing", "createdb")],
)
def test_a_database_that_cannot_be_reached_fails_the_check(
    checkout: Checkout, docker_does: str, message: str
) -> None:
    checkout.db_up.unlink()

    result = checkout.run(DOCKER_DOES=docker_does)

    assert result.returncode != 0
    assert message in result.stderr
    assert not any(call.startswith(("alembic", "pytest")) for call in checkout.calls())


def test_compose_is_not_started_for_a_database_on_another_port(checkout: Checkout) -> None:
    checkout.db_up.unlink()

    result = checkout.run(TEST_DATABASE_URL="postgresql+psycopg://u:p@localhost:6000/other_test")

    assert result.returncode != 0
    assert not any(call.startswith("docker") for call in checkout.calls())


def test_a_second_check_on_the_same_database_waits_then_gives_up(checkout: Checkout) -> None:
    with checkout.lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        result = checkout.run(CHECK_LOCK_WAIT="1")

    assert result.returncode != 0
    assert "another check still holds" in result.stderr
    assert not any("reset" in call or call.startswith("alembic") for call in checkout.calls())
    # The lock file stays behind; it blocks nobody once its holder is gone.
    assert checkout.run(CHECK_LOCK_WAIT="1").returncode == 0


def test_a_checkout_with_no_venv_says_how_to_make_one(checkout: Checkout) -> None:
    (checkout.root / ".venv" / "bin" / "python").unlink()

    result = checkout.run()

    assert result.returncode != 0
    assert "scripts/install.sh" in result.stderr
    assert checkout.calls() == []


INSTALL = [
    "uv venv --allow-existing --python 3.12 .venv",
    "uv pip install --python .venv/bin/python -e .[dev]",
    "playwright install chromium",
]


@pytest.mark.parametrize("failing", range(len(INSTALL)))
def test_a_failed_install_stops_there_and_can_be_run_again(
    checkout: Checkout, failing: int
) -> None:
    result = checkout.run(script="install.sh", FAIL_ON=INSTALL[failing])

    assert result.returncode != 0
    assert checkout.calls() == INSTALL[: failing + 1]

    checkout.calls_file.unlink()
    assert checkout.run(script="install.sh").returncode == 0
    assert checkout.calls() == INSTALL


def test_install_takes_no_arguments(checkout: Checkout) -> None:
    assert checkout.run("--clear", script="install.sh").returncode != 0
    assert checkout.calls() == []
