"""Library DomainAdapter binding the 5-table schema to engine_core (zero industrial imports)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from engine_core import (
    AuthorizationPolicy,
    DomainAdapter,
    EntitySpec,
    FieldSpec,
    LifecyclePolicy,
    RelationalQuery,
    RelationshipSpec,
    ResponseMeta,
    ToolSpec,
    execute_relational_query,
)

from .schema import Author, Book, Loan, Member, Reservation


class _BookIdInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    book_id: str = Field(pattern=r"^B\d{3}$")


class _AuthorBooksInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    author_id: str = Field(pattern=r"^A\d{3}$")
    exclude_book_id: str | None = Field(default=None, pattern=r"^B\d{3}$")


def build_library_adapter() -> DomainAdapter:
    """Construct an immutable, self-contained DomainAdapter for library management."""
    entities = {
        "authors": EntitySpec(
            name="authors",
            model=Author,
            primary_key=("id",),
            aliases=("author", "writer", "writers"),
            default_select=("id", "name", "country"),
            fields={
                "id": FieldSpec("id", "string"),
                "name": FieldSpec("name", "string"),
                "country": FieldSpec("country", "string"),
            },
        ),
        "books": EntitySpec(
            name="books",
            model=Book,
            primary_key=("id",),
            aliases=("book", "title", "titles"),
            default_select=("id", "title", "author_id", "category", "published_year"),
            fields={
                "id": FieldSpec("id", "string"),
                "title": FieldSpec("title", "string"),
                "author_id": FieldSpec("author_id", "string"),
                "category": FieldSpec("category", "string"),
                "published_year": FieldSpec("published_year", "integer", aggregatable=True),
            },
        ),
        "members": EntitySpec(
            name="members",
            model=Member,
            primary_key=("id",),
            aliases=("member", "patron", "patrons", "borrower"),
            default_select=("id", "name", "tier"),
            customer_scoped=True,
            customer_field="id",
            fields={
                "id": FieldSpec("id", "string"),
                "name": FieldSpec("name", "string"),
                "email": FieldSpec("email", "string", sensitive=True),
                "tier": FieldSpec("tier", "string"),
            },
        ),
        "loans": EntitySpec(
            name="loans",
            model=Loan,
            primary_key=("id",),
            aliases=("loan", "checkout", "borrowings"),
            default_select=("id", "book_id", "member_id", "due_on", "status"),
            customer_scoped=True,
            customer_field="member_id",
            fields={
                "id": FieldSpec("id", "string"),
                "book_id": FieldSpec("book_id", "string"),
                "member_id": FieldSpec("member_id", "string"),
                "loaned_on": FieldSpec("loaned_on", "date"),
                "due_on": FieldSpec("due_on", "date"),
                "returned_on": FieldSpec("returned_on", "date", nullable=True),
                "status": FieldSpec("status", "string"),
            },
        ),
        "reservations": EntitySpec(
            name="reservations",
            model=Reservation,
            primary_key=("id",),
            aliases=("reservation", "hold", "holds"),
            default_select=("id", "book_id", "member_id", "reserved_on", "status"),
            customer_scoped=True,
            customer_field="member_id",
            fields={
                "id": FieldSpec("id", "string"),
                "book_id": FieldSpec("book_id", "string"),
                "member_id": FieldSpec("member_id", "string"),
                "reserved_on": FieldSpec("reserved_on", "date"),
                "status": FieldSpec("status", "string"),
            },
        ),
    }
    relationships = (
        RelationshipSpec("authors", "books", ("id",), ("author_id",), "one_to_many"),
        RelationshipSpec("books", "loans", ("id",), ("book_id",), "one_to_many"),
        RelationshipSpec("members", "loans", ("id",), ("member_id",), "one_to_many"),
        RelationshipSpec("books", "reservations", ("id",), ("book_id",), "one_to_many"),
        RelationshipSpec("members", "reservations", ("id",), ("member_id",), "one_to_many"),
    )
    lifecycles = {
        "loans": LifecyclePolicy(
            entity="loans",
            status_field="status",
            statuses=frozenset({"active", "returned", "overdue"}),
            active_statuses=frozenset({"active", "overdue"}),
            terminal_statuses=frozenset({"returned"}),
        ),
        "reservations": LifecyclePolicy(
            entity="reservations",
            status_field="status",
            statuses=frozenset({"active", "fulfilled", "cancelled"}),
            active_statuses=frozenset({"active"}),
            terminal_statuses=frozenset({"fulfilled", "cancelled"}),
        ),
    }
    auth = AuthorizationPolicy(
        default_scope="internal",
        tenant_scoped_entities=frozenset({"members", "loans", "reservations"}),
        tenant_field_by_entity={
            "members": "id",
            "loans": "member_id",
            "reservations": "member_id",
        },
    )

    # Holder populated after DomainAdapter creation so tool closures capture the immutable adapter.
    adapter_box: list[DomainAdapter] = []

    def get_book(session: Session, args: _BookIdInput) -> dict:
        row = session.get(Book, args.book_id)
        if row is None:
            return {}
        return {"id": row.id, "title": row.title, "author_id": row.author_id, "category": row.category}

    def list_author_books(session: Session, args: _AuthorBooksInput) -> dict:
        items = [{"entity": "books", "field": "author_id", "operator": "eq", "value": args.author_id}]
        if args.exclude_book_id:
            items.append({"entity": "books", "field": "id", "operator": "ne", "value": args.exclude_book_id})
        q = RelationalQuery.model_validate(
            {
                "source_entity": "books",
                "where": {"logic": "and", "items": items},
                "order_by": [{"target": "id", "descending": False}],
            }
        )
        return execute_relational_query(session, adapter_box[0], q)

    adapter = DomainAdapter(
        domain_name="library",
        entities=entities,
        relationships=relationships,
        lifecycles=lifecycles,
        vocabulary={
            "overdue_loans": ("overdue", "late loan", "past due"),
            "active_loans": ("active loan", "checked out", "currently borrowed"),
            "active_reservations": ("active reservation", "active hold"),
        },
        authorization=auth,
        response_meta=ResponseMeta(
            entity_labels={"books": "Books", "authors": "Authors", "members": "Members", "loans": "Loans", "reservations": "Reservations"},
            field_labels={"published_year": "Year Published", "due_on": "Due Date"},
        ),
        tools=(
            ToolSpec("get_book", _BookIdInput, get_book, "Look up one exact book by ID.", entity="books"),
            ToolSpec("list_author_books", _AuthorBooksInput, list_author_books, "List books by author with optional exclusion.", entity="books"),
        ),
    )
    adapter_box.append(adapter)
    return adapter
