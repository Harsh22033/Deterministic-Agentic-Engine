"""Minimal library-management reference adapter demonstrating engine_core portability."""

from .adapter import build_library_adapter
from .schema import Author, Base, Book, Loan, Member, Reservation, build_library_fixture

__all__ = [
    "Author",
    "Base",
    "Book",
    "Loan",
    "Member",
    "Reservation",
    "build_library_adapter",
    "build_library_fixture",
]
