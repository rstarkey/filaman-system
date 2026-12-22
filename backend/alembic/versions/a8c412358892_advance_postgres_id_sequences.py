"""advance postgres id sequences

The API used to insert spools, filaments and manufacturers with ids it chose
itself, and backup imports insert every row with its original id. PostgreSQL
does not advance a sequence for an explicit id, so the next insert that left the
id to the database (a plugin, for example) failed with a duplicate key. SQLite
and MySQL advance their counters themselves.

Revision ID: a8c412358892
Revises: c7e3a9f1d542
Create Date: 2026-12-21 20:48:18.357359

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'a8c412358892'
down_revision: Union[str, Sequence[str], None] = 'c7e3a9f1d542'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    # A sequence never moves back, so the ids of deleted rows are not handed out again.
    op.execute(
        """
        DO $$
        DECLARE item record;
        BEGIN
            FOR item IN
                SELECT * FROM (
                    SELECT table_schema, table_name, column_name, pg_get_serial_sequence(
                        format('%I.%I', table_schema, table_name), column_name
                    ) AS sequence
                    FROM information_schema.columns
                    WHERE table_schema = current_schema()
                ) AS columns
                WHERE sequence IS NOT NULL
            LOOP
                EXECUTE format(
                    'SELECT setval(%L, max(%I)) FROM %I.%I '
                    'HAVING max(%I) >= (SELECT last_value FROM %s)',
                    item.sequence, item.column_name, item.table_schema,
                    item.table_name, item.column_name, item.sequence
                );
            END LOOP;
        END $$
        """
    )


def downgrade() -> None:
    """Nothing to undo: a sequence that is ahead is harmless."""
