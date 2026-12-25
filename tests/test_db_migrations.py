from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from industrial.db import (
    migration_heads,
    validate_migration_heads,
    verify_migration_revision,
)


def write_revision(path: Path, revision: str, down_revision: str | None):
    path.write_text(
        f"revision = {revision!r}\ndown_revision = {down_revision!r}\n"
    )


def test_supported_heads_follow_additive_alembic_revisions(tmp_path):
    versions = tmp_path / "versions"
    versions.mkdir()
    write_revision(versions / "0001_base.py", "base", None)
    write_revision(versions / "0002_added.py", "added", "base")

    heads = migration_heads(tmp_path)

    assert heads == frozenset({"added"})
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE alembic_version (version_num TEXT)"))
        connection.execute(text("INSERT INTO alembic_version VALUES ('added')"))
        verify_migration_revision(connection, heads)
        connection.execute(text("UPDATE alembic_version SET version_num='base'"))
        with pytest.raises(RuntimeError, match="Check database migrations"):
            verify_migration_revision(connection, heads)
    engine.dispose()


def test_checked_in_migration_head_is_discovered_without_a_version_literal():
    heads = migration_heads()
    assert heads

    stale = {f"outdated-{head}" for head in heads}
    with pytest.raises(RuntimeError, match="Check database migrations"):
        validate_migration_heads(stale, heads)
