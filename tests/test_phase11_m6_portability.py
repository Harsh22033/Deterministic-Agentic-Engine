"""Phase 11 M6 framework decoupling, AST boundary, and library portability tests."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from engine_core import (
    AggregationReq,
    AuthorizationError,
    DAGTask,
    ExclusionReq,
    RelationalQuery,
    SemanticContract,
    ToolRegistry,
    UnsupportedError,
    ValidationError,
    execute_dag,
    execute_relational_query,
    shortest_join_path,
    validate_relational_semantics,
)
from reference_domains.library import build_library_adapter, build_library_fixture

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_DOMAIN_MODS = {
    "industrial.models",
    "industrial.routing",
    "industrial.domain_catalog",
    "industrial.queries",
    "industrial.business_terms",
    "industrial.workflows",
    "industrial.commands",
}


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(), str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


def test_ast_boundary_engine_core_has_zero_domain_imports():
    for py_file in (ROOT / "engine_core").rglob("*.py"):
        imports = _imported_modules(py_file)
        assert not any(m.startswith(("industrial", "reference_domains")) for m in imports), (
            f"{py_file} violated domain boundary: {sorted(imports)}"
        )


def test_ast_boundary_library_adapter_has_zero_industrial_imports():
    for py_file in (ROOT / "reference_domains" / "library").rglob("*.py"):
        imports = _imported_modules(py_file)
        assert not any(m.startswith("industrial") for m in imports), (
            f"{py_file} imported industrial module: {sorted(imports)}"
        )


def test_ast_boundary_existing_pure_modules_stay_domain_free():
    for rel in ("industrial/approval.py", "industrial/planning/graph.py"):
        imports = _imported_modules(ROOT / rel)
        bad = {m for m in imports if m in FORBIDDEN_DOMAIN_MODS or m.startswith("industrial.")}
        assert not bad, f"{rel} gained domain imports: {sorted(bad)}"


def test_library_portability_all_seven_scenarios_against_independent_sql():
    adapter = build_library_adapter()
    engine = build_library_fixture()
    registry = ToolRegistry(adapter.tools)
    try:
        with Session(engine) as s:
            # 1. List all overdue loans.
            exp_overdue = {r[0] for r in s.execute(text("SELECT id FROM lib_loans WHERE status='overdue'")).all()}
            q1 = RelationalQuery.model_validate(
                {
                    "source_entity": "loans",
                    "where": {"entity": "loans", "field": "status", "operator": "eq", "value": "overdue"},
                    "order_by": [{"target": "id", "descending": False}],
                }
            )
            r1 = execute_relational_query(s, adapter, q1)
            assert {row["id"] for row in r1["rows"]} == exp_overdue == {"L001", "L008"}

            # 2. Which members have more than three active loans? (uses lifecycle active_statuses)
            active_statuses = sorted(adapter.lifecycles["loans"].active_statuses)
            exp_heavy = {
                r[0]
                for r in s.execute(
                    text(
                        "SELECT member_id FROM lib_loans WHERE status IN ('active','overdue') "
                        "GROUP BY member_id HAVING COUNT(DISTINCT id) > 3"
                    )
                ).all()
            }
            joins_ml = shortest_join_path(adapter, "members", "loans")
            q2 = RelationalQuery.model_validate(
                {
                    "source_entity": "members",
                    "joins": [j.model_dump() for j in joins_ml],
                    "select": [{"entity": "members", "field": "id"}, {"entity": "members", "field": "name"}],
                    "metrics": [{"function": "count_distinct", "entity": "loans", "field": "id", "alias": "active_loans"}],
                    "where": {"entity": "loans", "field": "status", "operator": "in", "value": active_statuses},
                    "group_by": [{"entity": "members", "field": "id"}, {"entity": "members", "field": "name"}],
                    "having": [{"metric_alias": "active_loans", "operator": "gt", "value": 3}],
                }
            )
            r2 = execute_relational_query(s, adapter, q2)
            assert {row["id"] for row in r2["rows"]} == exp_heavy == {"M001"}

            # 3. Show the number of books by category.
            exp_cats = dict(s.execute(text("SELECT category, COUNT(*) FROM lib_books GROUP BY category")).all())
            q3 = RelationalQuery.model_validate(
                {
                    "source_entity": "books",
                    "select": [{"entity": "books", "field": "category"}],
                    "metrics": [{"function": "count", "entity": "books", "alias": "book_count"}],
                    "group_by": [{"entity": "books", "field": "category"}],
                    "order_by": [{"target": "category", "descending": False}],
                }
            )
            r3 = execute_relational_query(s, adapter, q3)
            assert {row["category"]: row["book_count"] for row in r3["rows"]} == exp_cats

            # 4. Find the author of book B001 and list their other books (DAG + $ref + exclusion).
            exp_other = {
                r[0]
                for r in s.execute(
                    text(
                        "SELECT id FROM lib_books WHERE author_id=(SELECT author_id FROM lib_books WHERE id='B001') "
                        "AND id != 'B001'"
                    )
                ).all()
            }
            dag_res = execute_dag(
                (
                    DAGTask(id=1, tool="get_book", arguments={"book_id": "B001"}),
                    DAGTask(
                        id=2,
                        tool="list_author_books",
                        arguments={"author_id": {"$ref": "1.author_id"}, "exclude_book_id": "B001"},
                        dependencies=(1,),
                    ),
                ),
                registry,
                s,
            )
            assert dag_res.order == (1, 2)
            other_ids = {row["id"] for row in dag_res.outputs[2]["rows"]}
            assert other_ids == exp_other == {"B002"}
            assert "B001" not in other_ids

            # 5. List books published between 1970 and 1990.
            exp_years = {
                r[0]
                for r in s.execute(text("SELECT id FROM lib_books WHERE published_year BETWEEN 1970 AND 1990")).all()
            }
            q5 = RelationalQuery.model_validate(
                {
                    "source_entity": "books",
                    "where": {"entity": "books", "field": "published_year", "operator": "between", "value": [1970, 1990]},
                }
            )
            r5 = execute_relational_query(s, adapter, q5)
            assert {row["id"] for row in r5["rows"]} == exp_years == {"B004", "B005", "B006"}

            # 6. Show members who have active reservations but no active loans (EXISTS + NOT EXISTS).
            exp_wait = {
                r[0]
                for r in s.execute(
                    text(
                        "SELECT m.id FROM lib_members m "
                        "WHERE EXISTS (SELECT 1 FROM lib_reservations r WHERE r.member_id=m.id AND r.status='active') "
                        "AND NOT EXISTS (SELECT 1 FROM lib_loans l WHERE l.member_id=m.id AND l.status IN ('active','overdue'))"
                    )
                ).all()
            }
            q6 = RelationalQuery.model_validate(
                {
                    "source_entity": "members",
                    "exists_filters": [
                        {
                            "child_entity": "reservations",
                            "negated": True,
                            "where": {"entity": "reservations", "field": "status", "operator": "eq", "value": "active"},
                        },
                        {
                            "child_entity": "loans",
                            "negated": False,
                            "where": {"entity": "loans", "field": "status", "operator": "in", "value": active_statuses},
                        },
                    ],
                }
            )
            r6 = execute_relational_query(s, adapter, q6)
            assert {row["id"] for row in r6["rows"]} == exp_wait == {"M003"}

            # 7. Find the five most frequently borrowed books.
            exp_top5 = [
                (r[0], r[1])
                for r in s.execute(
                    text(
                        "SELECT b.id, COUNT(l.id) AS cnt FROM lib_books b "
                        "JOIN lib_loans l ON l.book_id=b.id "
                        "GROUP BY b.id ORDER BY cnt DESC, b.id ASC LIMIT 5"
                    )
                ).all()
            ]
            joins_bl = shortest_join_path(adapter, "books", "loans")
            q7 = RelationalQuery.model_validate(
                {
                    "source_entity": "books",
                    "joins": [j.model_dump() for j in joins_bl],
                    "select": [{"entity": "books", "field": "id"}, {"entity": "books", "field": "title"}],
                    "metrics": [{"function": "count", "entity": "loans", "field": "id", "alias": "borrow_count"}],
                    "group_by": [{"entity": "books", "field": "id"}, {"entity": "books", "field": "title"}],
                    "order_by": [
                        {"target": "borrow_count", "descending": True},
                        {"target": "id", "descending": False},
                    ],
                    "limit": 5,
                }
            )
            r7 = execute_relational_query(s, adapter, q7)
            assert [(row["id"], row["borrow_count"]) for row in r7["rows"]] == exp_top5
    finally:
        engine.dispose()


def test_library_security_authorization_and_unsupported_boundaries():
    adapter = build_library_adapter()
    engine = build_library_fixture()
    registry = ToolRegistry(adapter.tools)
    try:
        with Session(engine) as s:
            # Tenant authorization cannot be bypassed by OR predicate!
            q_bypass = RelationalQuery.model_validate(
                {
                    "source_entity": "loans",
                    "where": {
                        "logic": "or",
                        "items": [
                            {"entity": "loans", "field": "member_id", "operator": "eq", "value": "M001"},
                            {"entity": "loans", "field": "member_id", "operator": "eq", "value": "M002"},
                        ],
                    },
                }
            )
            res = execute_relational_query(s, adapter, q_bypass, authorized_tenant="M002")
            assert res["rows"] and all(r["member_id"] == "M002" for r in res["rows"])

            # Sensitive field (members.email) is denied by adapter allowlist
            q_sens = RelationalQuery.model_validate(
                {"source_entity": "members", "select": [{"entity": "members", "field": "email"}]}
            )
            with pytest.raises(ValueError, match="unauthorized"):
                execute_relational_query(s, adapter, q_sens)

            # Unsupported tool fails closed
            with pytest.raises(UnsupportedError):
                registry.invoke("forecast_late_fees", {}, s, frozenset({"read"}))

            # Missing permission fails closed
            with pytest.raises(AuthorizationError):
                registry.invoke("get_book", {"book_id": "B001"}, s, frozenset())

            # Cycle in DAG fails closed
            with pytest.raises(ValidationError, match="cycle"):
                execute_dag(
                    (
                        DAGTask(id=1, tool="get_book", arguments={"book_id": "B001"}, dependencies=(2,)),
                        DAGTask(id=2, tool="get_book", arguments={"book_id": "B002"}, dependencies=(1,)),
                    ),
                    registry,
                    s,
                )
    finally:
        engine.dispose()


def test_engine_core_semantic_validator_mutations_and_multi_registry_isolation():
    contract = SemanticContract(
        entities=("books", "loans"),
        aggregations=(AggregationReq(function="count", field="id"),),
        group_by=(("books", "id"),),
        exclusions=(ExclusionReq(entity="books", field="id", value="B001"),),
        require_not_exists=True,
        date_bounds=(1970, 1990),
        authorized_tenant="M002",
    )
    valid = RelationalQuery.model_validate(
        {
            "source_entity": "books",
            "joins": [{"source_entity": "books", "target_entity": "loans", "join_type": "inner"}],
            "select": [{"entity": "books", "field": "id"}],
            "metrics": [{"function": "count", "entity": "loans", "field": "id", "alias": "c"}],
            "where": {
                "logic": "and",
                "items": [
                    {"entity": "books", "field": "id", "operator": "ne", "value": "B001"},
                    {"entity": "books", "field": "published_year", "operator": "between", "value": [1970, 1990]},
                ],
            },
            "exists_filters": [{"child_entity": "loans", "negated": False}],
            "group_by": [{"entity": "books", "field": "id"}],
            "authorization_scope": "tenant_bound",
            "authorized_tenant": "M002",
        }
    )
    assert validate_relational_semantics(contract, valid) == []
    assert "missing_aggregation:count:id" in validate_relational_semantics(contract, valid.model_copy(update={"metrics": ()}))
    assert "missing_group_by:books.id" in validate_relational_semantics(contract, valid.model_copy(update={"group_by": ()}))
    assert "missing_not_exists" in validate_relational_semantics(contract, valid.model_copy(update={"exists_filters": ()}))
    assert "missing_tenant_authorization" in validate_relational_semantics(
        contract, valid.model_copy(update={"authorization_scope": "internal", "authorized_tenant": None})
    )

    # Multi-domain registry isolation: zero shared global state
    lib_reg = ToolRegistry(build_library_adapter().tools)
    empty_reg = ToolRegistry()
    assert "get_book" in lib_reg.names()
    assert "get_book" not in empty_reg.names()
