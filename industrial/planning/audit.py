"""Persist actor-scoped execution traces; credentials and private reasoning are excluded."""

import re

from pydantic import TypeAdapter
from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    Float,
    Integer,
    MetaData,
    String,
    Table,
    func,
    select,
)

from industrial.db import MAIN, TEST, engine, verify

metadata = MetaData()
_JSON_FIELDS = TypeAdapter(dict)
SENSITIVE = re.compile(
    r"(?i)\b(password|api[_ -]?key|secret|token|credential)\b\s*[:=]\s*([^\s,;]+)"
)


def redact_input(value):
    return SENSITIVE.sub(r"\1=[REDACTED]", value)


def stamp(name):
    return Column(name, DateTime(timezone=True), server_default=func.now())


runs = Table(
    "planner_runs",
    metadata,
    Column("id", String, primary_key=True),
    Column("actor", String),
    Column("status", String),
    Column("decision", String),
    Column("error_code", String),
    Column("metrics", JSON),
    Column("input", String),
    Column("intent", JSON),
    Column("route", JSON),
    Column("candidate_tools", JSON),
    Column("planner_output", JSON),
    Column("validated_plan", JSON),
    Column("trace", JSON),
    Column("final_answer", String),
    Column("path", String),
    stamp("created_at"),
    stamp("updated_at"),
)
tasks = Table(
    "planner_tasks",
    metadata,
    Column("run_id", String, primary_key=True),
    Column("task_id", Integer, primary_key=True),
    Column("tool", String),
    Column("dependencies", JSON),
    Column("status", String),
    Column("execution_id", String),
    Column("error_code", String),
    Column("elapsed_ms", Float),
    Column("arguments", JSON),
    Column("result", JSON),
    stamp("updated_at"),
)
evaluations = Table(
    "planner_evaluations",
    metadata,
    Column("run_id", String, primary_key=True),
    Column("suite", String),
    Column("case_id", String),
    Column("scores", JSON),
    stamp("created_at"),
)


def ready(database=MAIN):
    with engine(database).connect() as c:
        verify(c, database)
        for table in (runs, tasks, evaluations):
            c.execute(select(table).limit(0))


class Journal:
    def __init__(self, run_id, actor, bind=None):
        self.id, self.actor = run_id, actor
        self.bind = bind if bind is not None else engine()

    def log(self, stmt):
        with self.bind.begin() as c:
            c.execute(stmt)

    def begin(self, **values):
        if isinstance(values.get("intent"), dict):
            # Typed filters include dates and Decimal quantities. Preserve exact
            # values as ISO/decimal strings in JSON, including nested DAG intents.
            values["intent"] = _JSON_FIELDS.dump_python(values["intent"], mode="json")
        if isinstance(values.get("input"), str):
            values["input"] = redact_input(values["input"])
        self.log(
            runs.insert().values(
                id=self.id, actor=self.actor, status="planning", metrics={}, **values
            )
        )

    def update(self, status, **values):
        self.log(
            runs.update()
            .where(runs.c.id == self.id)
            .values(status=status, updated_at=func.now(), **values)
        )

    def prepare(self, plan):
        with self.bind.begin() as c:
            c.execute(
                tasks.insert(),
                [
                    {
                        "run_id": self.id,
                        "task_id": t.id,
                        "tool": t.tool,
                        "dependencies": t.dependencies,
                        "status": "pending",
                    }
                    for t in plan.tasks
                ],
            )
            c.execute(
                runs.update()
                .where(runs.c.id == self.id)
                .values(status="running", decision=plan.decision, updated_at=func.now())
            )

    def task(self, task_id, status, **values):
        self.log(
            tasks.update()
            .where(tasks.c.run_id == self.id, tasks.c.task_id == task_id)
            .values(status=status, updated_at=func.now(), **values)
        )

    def trace(self, **values):
        self.log(
            runs.update()
            .where(runs.c.id == self.id, runs.c.actor == self.actor)
            .values(updated_at=func.now(), **values)
        )

    def read(self):
        with self.bind.connect() as c:
            row = (
                c.execute(
                    select(runs).where(runs.c.id == self.id, runs.c.actor == self.actor)
                )
                .mappings()
                .first()
            )
            if row:
                return dict(
                    row,
                    tasks=[
                        dict(t)
                        for t in c.execute(
                            select(tasks)
                            .where(tasks.c.run_id == self.id)
                            .order_by(tasks.c.task_id)
                        ).mappings()
                    ],
                )

    @staticmethod
    def history(actor, limit=100, bind=None):
        with (bind if bind is not None else engine()).connect() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    select(
                        runs.c.id,
                        runs.c.status,
                        runs.c.path,
                        runs.c.input,
                        runs.c.metrics,
                        runs.c.created_at,
                    )
                    .where(runs.c.actor == actor)
                    .order_by(runs.c.created_at.desc())
                    .limit(limit)
                ).mappings()
            ]


def score(run_id, suite, case_id, scores):
    with engine(TEST).begin() as c:
        c.execute(
            evaluations.insert().values(
                run_id=run_id, suite=suite, case_id=case_id, scores=scores
            )
        )
