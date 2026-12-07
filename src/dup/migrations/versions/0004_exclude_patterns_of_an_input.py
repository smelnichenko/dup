"""exclude patterns of an input

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-07 17:27:03.855243

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0004'
down_revision: Union[str, Sequence[str], None] = '0003'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("ALTER TABLE inputs ADD COLUMN excludes BLOB[]")
    op.execute("ALTER TABLE scans ADD COLUMN excludes BLOB[]")


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("ALTER TABLE scans DROP COLUMN excludes")
    op.execute("ALTER TABLE inputs DROP COLUMN excludes")
