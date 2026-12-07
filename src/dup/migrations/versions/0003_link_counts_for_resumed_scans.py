"""link counts for resumed scans

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-07 16:11:04.034746

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0003'
down_revision: Union[str, Sequence[str], None] = '0002'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("ALTER TABLE scan_stats ADD COLUMN nlink INTEGER")


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("ALTER TABLE scan_stats DROP COLUMN nlink")
