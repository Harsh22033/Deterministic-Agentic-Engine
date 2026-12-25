from alembic import context

from industrial.db import MAIN, TEST, engine, verify
from industrial.models import Base

target = context.get_x_argument(as_dictionary=True).get("database", MAIN)
if target not in (MAIN, TEST):
    raise ValueError("Unknown migration target")
if context.is_offline_mode():
    context.configure(
        url="postgresql+psycopg://", literal_binds=True, target_metadata=Base.metadata
    )
    with context.begin_transaction():
        context.run_migrations()
else:
    with engine(target, migrate=True).begin() as conn:
        verify(conn, target, migrate=True)
        context.configure(connection=conn, target_metadata=Base.metadata)
        with context.begin_transaction():
            context.run_migrations()
