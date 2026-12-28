"""Gives every test its own database, in a temporary PostgreSQL server made for the test run.

Set HARNESS_TEST_DSN to use an existing server instead. It must allow CREATE DATABASE.
"""

import os
import shutil
import subprocess
import tempfile
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from support import LEASE_SECONDS

from agent_harness.store import Store


@pytest.fixture(scope="session")
def server_dsn():
    if dsn := os.environ.get("HARNESS_TEST_DSN"):
        yield dsn
        return
    if not shutil.which("initdb"):
        pytest.exit("Install PostgreSQL, or set HARNESS_TEST_DSN.", returncode=1)
    root = tempfile.mkdtemp(prefix="ah-")
    data = f"{root}/data"
    quiet = {"check": True, "stdout": subprocess.DEVNULL}
    try:
        subprocess.run(
            ["initdb", "-D", data, "-U", "test", "-A", "trust", "-E", "UTF8", "--no-locale"],
            **quiet,
        )
        options = f"-c listen_addresses='' -c fsync=off -c max_connections=200 -k {root}"
        start = ["pg_ctl", "-D", data, "-l", f"{root}/log", "-o", options, "-w", "start"]
        subprocess.run(start, **quiet)
        try:
            yield make_conninfo(host=root, user="test", dbname="postgres")
        finally:
            subprocess.run(["pg_ctl", "-D", data, "-m", "immediate", "-w", "stop"], **quiet)
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def dsn(server_dsn):
    name = f"test_{uuid4().hex}"
    with psycopg.connect(server_dsn, autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name}")
    yield make_conninfo(server_dsn, dbname=name)
    with psycopg.connect(server_dsn, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE {name} WITH (FORCE)")


@pytest.fixture
async def store(dsn):
    async with Store(dsn, lease_seconds=LEASE_SECONDS) as store:
        await store.migrate()
        yield store


@pytest.fixture
def toolbox_db(tmp_path):
    return tmp_path / "toolbox.db"
