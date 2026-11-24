"""Fast local test database: run the whole test suite in seconds instead of minutes.

The normal tests talk to Supabase over the internet, so each query pays a round trip. This script
starts a throwaway Postgres in Docker (compose profile "test"), creates the same roles and schema
as production, runs the migrations, and runs pytest against it. Your .env and Supabase are never
touched: the connection settings below are passed to the child processes only.

    python scripts/local_test_db.py --test            start everything, run all tests
    python scripts/local_test_db.py --test tests/test_api.py -x      pass options to pytest
    python scripts/local_test_db.py                   just start and prepare the database
    python scripts/local_test_db.py --down            stop the containers (data is wiped)
    python scripts/local_test_db.py --no-docker       use a Postgres already running on port 5433

The database lives in memory (tmpfs), so stopping the container wipes it. That is intended.
"""

import argparse
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parent.parent
HOST, PORT, DB = "localhost", 5433, "nyaya"
SUPERUSER_DSN = f"postgresql://postgres:postgres@{HOST}:{PORT}/{DB}"
APP_PASSWORD, MIGRATOR_PASSWORD = "local-app-pass", "local-mig-pass"  # local throwaway only
ROLES_SQL = ROOT / "db" / "001_roles_and_schema.sql"


def run(cmd: list[str], env: dict[str, str] | None = None) -> int:
    print("$", " ".join(cmd))
    return subprocess.run(cmd, cwd=ROOT, env=env, check=False).returncode


def wait_for_postgres(seconds: int = 60) -> None:
    deadline = time.monotonic() + seconds
    while True:
        try:
            psycopg.connect(SUPERUSER_DSN, connect_timeout=2).close()
            return
        except psycopg.OperationalError as error:
            if time.monotonic() > deadline:
                sys.exit(f"Postgres on port {PORT} did not become ready: {error}")
            time.sleep(1)


def create_roles_and_schema() -> None:
    """Run db/001_roles_and_schema.sql with local passwords, unless it already ran."""
    with psycopg.connect(SUPERUSER_DSN, autocommit=True) as conn:
        exists = conn.execute("select 1 from pg_roles where rolname = 'nyaya_app'").fetchone()
        if exists:
            print("roles and schema already exist, skipping")
            return
        sql = ROLES_SQL.read_text()
        sql = re.sub(
            r"(create role nyaya_migrator\s+login password )'[^']*'",
            rf"\1'{MIGRATOR_PASSWORD}'",
            sql,
            flags=re.IGNORECASE,
        )
        sql = re.sub(
            r"(create role nyaya_app\s+login password )'[^']*'",
            rf"\1'{APP_PASSWORD}'",
            sql,
            flags=re.IGNORECASE,
        )
        conn.execute(sql)  # type: ignore[arg-type]  # a plain script, no parameters
        print("created roles and schema")


def child_env() -> dict[str, str]:
    env = dict(os.environ)
    env["NYAYA_POSTGRES_DSN"] = (
        f"postgresql+asyncpg://nyaya_app:{APP_PASSWORD}@{HOST}:{PORT}/{DB}"
    )
    env["NYAYA_POSTGRES_MIGRATOR_DSN"] = (
        f"postgresql+psycopg://nyaya_migrator:{MIGRATOR_PASSWORD}@{HOST}:{PORT}/{DB}"
    )
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    return env


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--test", action="store_true", help="run pytest after preparing")
    parser.add_argument("--down", action="store_true", help="stop the containers and exit")
    parser.add_argument("--no-docker", action="store_true", help="do not touch Docker")
    args, pytest_args = parser.parse_known_args()

    if args.down:
        return run(["docker", "compose", "--profile", "test", "--profile", "core", "down"])

    if not args.no_docker:
        code = run(
            ["docker", "compose", "--profile", "test", "--profile", "core", "up", "-d",
             "postgres-test", "redis"]
        )
        if code:
            return code

    wait_for_postgres()
    create_roles_and_schema()
    env = child_env()
    code = run([sys.executable, "-m", "alembic", "upgrade", "head"], env)
    if code or not args.test:
        return code
    return run([sys.executable, "-m", "pytest", "-q", *pytest_args], env)


if __name__ == "__main__":
    sys.exit(main())
