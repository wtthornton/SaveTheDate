"""The database half of `scripts/check.sh`: which database it may touch, and touching it.

The check drops schemas and runs `alembic downgrade base`, which removes every table.
`guard` is an allow-list: it accepts a local psycopg URL whose database name ends in
`_test`, and refuses everything else. Every command here runs it first.

    python scripts/check_db.py guard    # print "<port> <database>", or refuse
    python scripts/check_db.py probe    # can the database be reached?
    python scripts/check_db.py reset    # empty its public schema

All three read the URL from TEST_DATABASE_URL, which `check.sh` always sets.
"""

from __future__ import annotations

import os
import re
import sys

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError, OperationalError

LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# Letters, digits and underscores only: the name also goes into a lock file's path.
TEST_DATABASE_NAME = re.compile(r"[A-Za-z0-9_]+_test")


class Refused(Exception):
    """The URL is not one the check may run against."""


def guard(raw: str) -> URL:
    # No message below repeats the URL: it carries a password.
    try:
        url = make_url(raw)
    except (ArgumentError, ValueError) as error:
        raise Refused("TEST_DATABASE_URL is not a database URL") from error
    if url.drivername != "postgresql+psycopg":
        raise Refused("TEST_DATABASE_URL must start with postgresql+psycopg://")
    # A query string can name another database or host (`?dbname=`), overriding the rest.
    if url.query:
        raise Refused("TEST_DATABASE_URL must not carry a query string")
    if url.host not in LOCAL_HOSTS:
        raise Refused(f"TEST_DATABASE_URL must point at this machine, not {url.host!r}")
    if url.database is None or not TEST_DATABASE_NAME.fullmatch(url.database):
        raise Refused(f"database {url.database!r} does not end in _test")
    return url


def probe(url: URL) -> None:
    engine = create_engine(url, connect_args={"connect_timeout": 5})
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    finally:
        engine.dispose()


def reset(url: URL) -> None:
    """Start the migration round trip from nothing, as CI's fresh database does.

    The test database is shared by every worktree, so an earlier run on another branch
    can leave it at a revision this one has never heard of, and Alembic then stops.
    """
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            connection.execute(text("CREATE SCHEMA public"))
    finally:
        engine.dispose()


def main(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0] not in {"guard", "probe", "reset"}:
        print("usage: check_db.py guard | probe | reset", file=sys.stderr)
        return 2
    try:
        url = guard(os.environ.get("TEST_DATABASE_URL", ""))
    except Refused as refusal:
        print(f"check_db.py: refused: {refusal}", file=sys.stderr)
        return 1
    if argv[0] == "guard":
        print(url.port or 5432, url.database)
    elif argv[0] == "probe":
        try:
            probe(url)
        except OperationalError as error:
            print(f"check_db.py: cannot reach the test database: {error.orig}", file=sys.stderr)
            return 1
    else:
        reset(url)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
