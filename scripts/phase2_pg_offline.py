"""Exercise DDL, seed rows and integrity in a disposable non-listening PostgreSQL 18 cluster."""

import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from psycopg.sql import Literal

from industrial.db import TEST
from industrial.seed import generate
from industrial.verify import CHECKS

BIN = Path("/usr/lib/postgresql/18/bin")


def single(directory, database, sql, expected_error=None):
    proc = subprocess.run(
        [BIN / "postgres", "--single", "-j", "-D", directory, database],
        input=sql.strip() + "\n\n",
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=True,
    )
    errors = re.findall(r"(?:ERROR|FATAL|PANIC):\s+([^\n]+)", proc.stdout)
    if expected_error:
        if len(errors) != 1 or expected_error not in errors[0]:
            raise RuntimeError(
                f"Expected PostgreSQL rejection: {expected_error}, got {errors}"
            )
    elif errors:
        raise RuntimeError(errors[:2])
    return proc.stdout


def literal(value):
    if isinstance(value, (dict, list)):
        value = json.dumps(value)
    return Literal(value).as_string()


def main():
    ddl = subprocess.check_output(
        [sys.executable, "-m", "alembic", "upgrade", "head", "--sql"], text=True
    )
    with tempfile.TemporaryDirectory(prefix="industrial-pg-test-") as directory:
        subprocess.run(
            [
                BIN / "initdb",
                "--no-sync",
                "--auth-local=peer",
                "--auth-host=scram-sha-256",
                "-D",
                directory,
                "-E",
                "UTF8",
                "--locale=C",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        single(directory, "postgres", f"CREATE DATABASE {TEST};")
        setup = """CREATE ROLE agent_user LOGIN;

CREATE ROLE industrial_migrator LOGIN;

CREATE SCHEMA industrial AUTHORIZATION industrial_migrator;

GRANT USAGE ON SCHEMA industrial TO agent_user;

SET search_path=industrial;

SET ROLE industrial_migrator;

"""
        single(directory, TEST, setup + ddl)
        owner = "SET search_path=industrial;\n\nSET ROLE industrial_migrator;\n\n"
        app = "SET search_path=industrial;\n\nSET ROLE agent_user;\n\n"
        groups = generate()
        sql = [owner + "BEGIN;"]
        for table, rows in groups.items():
            if not rows:
                continue
            columns = list(rows[0])
            for i in range(0, len(rows), 100):
                values = ",".join(
                    "(" + ",".join(literal(r[k]) for k in columns) + ")"
                    for r in rows[i : i + 100]
                )
                sql.append(
                    f"INSERT INTO {table} ({','.join(columns)}) VALUES {values};"
                )
        single(directory, TEST, "\n\n".join([*sql, "COMMIT;"]))
        statements = [f"SELECT count(*) AS {table} FROM {table};" for table in groups]
        statements.extend(query.strip() + ";" for query in CHECKS.values())
        output = single(directory, TEST, app + "\n\n".join(statements))
        counts = [int(n) for n in re.findall(r'1: \w+ = "(\d+)"', output)]
        expected = [len(rows) for rows in groups.values()] + [0] * len(CHECKS)
        if counts != expected:
            raise RuntimeError(f"Unexpected counts: {counts}")
        print(dict(zip(groups, counts[: len(groups)], strict=True)))
        print("PASS reconciliations", list(CHECKS))
        for sql, error in [
            ("DELETE FROM order_events WHERE false", "ledger is append only"),
            (
                "UPDATE inventory_movements SET kind='bad' WHERE false",
                "ledger is append only",
            ),
            ("TRUNCATE order_events", "ledger is append only"),
            (
                "UPDATE sales_orders SET status='open',version=version+1 WHERE id='SO-0001'",
                "invalid order",
            ),
            (
                "UPDATE inventory SET reserved=on_hand+1 WHERE part_code='BEARING-6204'",
                "check constraint",
            ),
        ]:
            single(
                directory, TEST, owner + "BEGIN;\n\n" + sql + ";\n\nROLLBACK;", error
            )
        single(
            directory,
            TEST,
            app + "DELETE FROM inventory_movements WHERE false;",
            "permission denied",
        )
        print(
            "PASS immutable ledgers, transition and stock guards, restricted application role"
        )


if __name__ == "__main__":
    main()
