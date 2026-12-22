import re

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def get_next_available_id(db: AsyncSession, Model) -> int:
    """Return the database's next id for ``Model``, never one of a deleted row."""
    return (await get_next_available_ids(db, Model, 1))[0]


async def get_next_available_ids(db: AsyncSession, Model, count: int) -> list[int]:
    """Return the database's next ``count`` ids for ``Model``."""
    table = Model.__tablename__
    dialect = db.get_bind().dialect
    if dialect.name == "postgresql":
        ids = await db.scalars(
            text(
                "SELECT nextval(pg_get_serial_sequence(:table, 'id')) "
                "FROM generate_series(1, :count)"
            ),
            {"table": table, "count": count},
        )
        return list(ids.all())
    # SQLite and MySQL advance their counter when the row is inserted.
    if dialect.name == "sqlite":
        last_id = await db.scalar(
            text("SELECT seq FROM sqlite_sequence WHERE name = :table"), {"table": table}
        )
        first = (last_id or 0) + 1
    else:
        # information_schema can return a counter that is up to a day old.
        name = dialect.identifier_preparer.quote(table)
        ddl = (await db.execute(text(f"SHOW CREATE TABLE {name}"))).one()[1]
        counter = re.search(r"ENGINE=\w+ AUTO_INCREMENT=(\d+)", ddl)
        first = int(counter.group(1)) if counter else 1
    return list(range(first, first + count))


async def advance_id_sequences(db: AsyncSession) -> None:
    """Move PostgreSQL id sequences past ids that were inserted explicitly.

    SQLite and MySQL do this themselves. A sequence never moves back, so the
    ids of deleted rows are not handed out again.
    """
    if db.get_bind().dialect.name != "postgresql":
        return
    statements = await db.scalars(
        text(
            """
            SELECT format(
                'SELECT setval(%L, max(%I)) FROM %I.%I '
                'HAVING max(%I) >= (SELECT last_value FROM %s)',
                sequence, column_name, table_schema, table_name, column_name, sequence
            )
            FROM (
                SELECT *, pg_get_serial_sequence(
                    format('%I.%I', table_schema, table_name), column_name
                ) AS sequence
                FROM information_schema.columns
                WHERE table_schema = current_schema()
            ) AS columns
            WHERE sequence IS NOT NULL
            """
        )
    )
    for statement in statements.all():
        await db.execute(text(statement))
