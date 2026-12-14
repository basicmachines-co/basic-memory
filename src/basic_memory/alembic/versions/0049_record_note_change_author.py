"""Record the signed-in author on each project change journal row.

A write from the web app or an OAuth client is signed by a person whose display
label the note's ``updated_by`` frontmatter carries, but the journal kept only the
person's stable id and the write's origin. MCP Events and the changes route publish
that label as ``author``, so the row has to keep the trusted value the runtime
boundary supplied.

Existing rows stay NULL. The label lives in Cloud's control plane, not in this
database, so there is nothing here to backfill it from; reading it back out of a
note's frontmatter would trust content that anyone can edit.

Revision ID: 0049
Revises: 0048
Create Date: 2026-12-13 23:45:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0049"
down_revision: Union[str, None] = "0048"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add accepted_project_note_change.author."""
    op.add_column(
        "accepted_project_note_change",
        sa.Column("author", sa.String(), nullable=True),
    )


def downgrade() -> None:
    """Drop accepted_project_note_change.author."""
    op.drop_column("accepted_project_note_change", "author")
