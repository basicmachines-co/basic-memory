"""Record the note type on each project change journal row.

MCP Events serves ``note.changed`` from ``accepted_project_note_change``, and a
subscriber can filter by the note's frontmatter ``type:``. The type has to be on the row:
a deleted note's entity is gone, and the entity's current type is not the type the note
had when the change was accepted.

Existing rows stay NULL. Backfilling them from ``entity`` would record today's type as
the type at write time, and deleted notes have no entity to read it from.

Revision ID: 0046
Revises: 0045
Create Date: 2026-12-07 14:36:50.278502

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0046"
down_revision: Union[str, None] = "0045"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add accepted_project_note_change.note_type."""
    op.add_column(
        "accepted_project_note_change",
        sa.Column("note_type", sa.String(), nullable=True),
    )


def downgrade() -> None:
    """Drop accepted_project_note_change.note_type."""
    op.drop_column("accepted_project_note_change", "note_type")
