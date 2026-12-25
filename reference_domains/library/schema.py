"""Isolated 5-table SQLAlchemy schema and deterministic synthetic library fixture."""

from __future__ import annotations

from datetime import date

from sqlalchemy import Column, Date, ForeignKey, Integer, String, create_engine
from sqlalchemy.orm import DeclarativeBase, Session
from sqlalchemy.pool import StaticPool


class Base(DeclarativeBase):
    pass


class Author(Base):
    __tablename__ = "lib_authors"
    id = Column(String(32), primary_key=True)
    name = Column(String(120), nullable=False)
    country = Column(String(64), nullable=False)


class Book(Base):
    __tablename__ = "lib_books"
    id = Column(String(32), primary_key=True)
    title = Column(String(180), nullable=False)
    author_id = Column(String(32), ForeignKey("lib_authors.id"), nullable=False)
    category = Column(String(64), nullable=False)
    published_year = Column(Integer, nullable=False)


class Member(Base):
    __tablename__ = "lib_members"
    id = Column(String(32), primary_key=True)
    name = Column(String(120), nullable=False)
    email = Column(String(180), nullable=False)
    tier = Column(String(32), nullable=False)


class Loan(Base):
    __tablename__ = "lib_loans"
    id = Column(String(32), primary_key=True)
    book_id = Column(String(32), ForeignKey("lib_books.id"), nullable=False)
    member_id = Column(String(32), ForeignKey("lib_members.id"), nullable=False)
    loaned_on = Column(Date, nullable=False)
    due_on = Column(Date, nullable=False)
    returned_on = Column(Date, nullable=True)
    status = Column(String(32), nullable=False)  # active, returned, overdue


class Reservation(Base):
    __tablename__ = "lib_reservations"
    id = Column(String(32), primary_key=True)
    book_id = Column(String(32), ForeignKey("lib_books.id"), nullable=False)
    member_id = Column(String(32), ForeignKey("lib_members.id"), nullable=False)
    reserved_on = Column(Date, nullable=False)
    status = Column(String(32), nullable=False)  # active, fulfilled, cancelled


def build_library_fixture():
    """Return an isolated in-memory SQLite engine populated with synthetic library data."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        s.add_all(
            [
                Author(id="A001", name="Ada Lovelace", country="UK"),
                Author(id="A002", name="Donald Knuth", country="US"),
                Author(id="A003", name="Barbara Liskov", country="US"),
                Book(id="B001", title="Notes on Engines", author_id="A001", category="computing", published_year=1843),
                Book(id="B002", title="Algorithmic Sketch", author_id="A001", category="computing", published_year=1845),
                Book(id="B003", title="Art of Programming", author_id="A002", category="computing", published_year=1968),
                Book(id="B004", title="Types and TeX", author_id="A002", category="systems", published_year=1984),
                Book(id="B005", title="Abstract Data Types", author_id="A003", category="systems", published_year=1974),
                Book(id="B006", title="Distributed Argus", author_id="A003", category="systems", published_year=1988),
                Book(id="B007", title="Modern Compilers", author_id="A002", category="compilers", published_year=2002),
                Member(id="M001", name="Alice Reader", tier="gold", email="alice@library.example"),
                Member(id="M002", name="Bob Scholar", tier="standard", email="bob@library.example"),
                Member(id="M003", name="Carol Waiter", tier="standard", email="carol@library.example"),
                Member(id="M004", name="Dan Idle", tier="standard", email="dan@library.example"),
                # M001 has 4 active loans (>3!)
                Loan(id="L001", book_id="B001", member_id="M001", loaned_on=date(2026, 11, 1), due_on=date(2026, 11, 15), status="overdue"),
                Loan(id="L002", book_id="B003", member_id="M001", loaned_on=date(2026, 12, 1), due_on=date(2027, 1, 15), status="active"),
                Loan(id="L003", book_id="B004", member_id="M001", loaned_on=date(2026, 12, 2), due_on=date(2027, 1, 16), status="active"),
                Loan(id="L004", book_id="B005", member_id="M001", loaned_on=date(2026, 12, 3), due_on=date(2027, 1, 17), status="active"),
                Loan(id="L005", book_id="B006", member_id="M001", loaned_on=date(2026, 12, 4), due_on=date(2027, 1, 18), status="active"),
                # M002 has 1 overdue + 1 returned + 1 active loan on popular B001/B003
                Loan(id="L006", book_id="B001", member_id="M002", loaned_on=date(2026, 10, 1), due_on=date(2026, 10, 15), returned_on=date(2026, 10, 12), status="returned"),
                Loan(id="L007", book_id="B003", member_id="M002", loaned_on=date(2026, 10, 5), due_on=date(2026, 10, 20), returned_on=date(2026, 10, 19), status="returned"),
                Loan(id="L008", book_id="B001", member_id="M002", loaned_on=date(2026, 11, 5), due_on=date(2026, 11, 20), status="overdue"),
                Loan(id="L009", book_id="B002", member_id="M002", loaned_on=date(2026, 9, 1), due_on=date(2026, 9, 15), returned_on=date(2026, 9, 10), status="returned"),
                Loan(id="L010", book_id="B004", member_id="M002", loaned_on=date(2026, 9, 2), due_on=date(2026, 9, 16), returned_on=date(2026, 9, 11), status="returned"),
                Loan(id="L011", book_id="B007", member_id="M002", loaned_on=date(2026, 9, 3), due_on=date(2026, 9, 17), returned_on=date(2026, 9, 12), status="returned"),
                Loan(id="L012", book_id="B003", member_id="M001", loaned_on=date(2026, 8, 1), due_on=date(2026, 8, 15), returned_on=date(2026, 8, 12), status="returned"),
                Loan(id="L013", book_id="B001", member_id="M004", loaned_on=date(2026, 7, 1), due_on=date(2026, 7, 15), returned_on=date(2026, 7, 10), status="returned"),
                # M003 has active reservation and NO active loans!
                Reservation(id="R001", book_id="B003", member_id="M003", reserved_on=date(2026, 12, 10), status="active"),
                # M001 has active reservation AND active loans (must NOT match reservation-without-loan!)
                Reservation(id="R002", book_id="B007", member_id="M001", reserved_on=date(2026, 12, 11), status="active"),
                # M004 has only cancelled reservation
                Reservation(id="R003", book_id="B002", member_id="M004", reserved_on=date(2026, 11, 1), status="cancelled"),
            ]
        )
        s.commit()
    return engine
