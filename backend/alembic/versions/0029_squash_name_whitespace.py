"""Collapse stray whitespace inside member names.

Names imported from the old spreadsheet could carry double spaces
("Michael  Hedges"), which showed on the public People page (issue #205).
The API now normalizes names on the way in; this fixes the stored rows.
Data-only, nothing to undo.

Revision ID: 0029
Revises: 0028
"""

from alembic import op

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None

NAME_COLUMNS = ("given_name", "middle_name", "family_name", "preferred_name")


def upgrade() -> None:
    for col in NAME_COLUMNS:
        op.execute(
            f"""
            UPDATE people
            SET {col} = btrim(regexp_replace({col}, '\\s+', ' ', 'g'))
            WHERE {col} IS NOT NULL AND {col} <> btrim(regexp_replace({col}, '\\s+', ' ', 'g'))
            """
        )


def downgrade() -> None:
    pass
