from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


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
