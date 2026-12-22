"""Anchor the pre-existing partial Phoenix schema revision.

The original revision file is unavailable in this checkout. The database
records this revision and contains a legacy schema that differs structurally
from the current 14-model application schema.
"""

from alembic import op


revision = "587681e50be6"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    # This revision already exists in the database; it is an Alembic history anchor.
    pass


def downgrade():
    pass
